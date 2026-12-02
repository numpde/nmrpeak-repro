"""Apply the selected retained runner lock under checkout and artifact leases."""

import argparse
import hashlib
import os
from pathlib import Path

from make.bootstrap.acquisition.tools.work import allocate_run, checkout_image_lease, complete_run, latest_output, read_record, run_lock, write_record
from repository_checks.nmrpeak_lock import check_lock, require_regular_file


def apply_staged(root, target, engine, revision):
    intent = root / 'families/nmrpeak/pyproject.toml'
    lock = root / f'families/nmrpeak/targets/{target}/requirements.lock'
    with checkout_image_lease(root, exclusive=True):
        selected, _facts = latest_output(root, 'lock', engine, 'runner-' + target)
        run = allocate_run(root, 'prepare', {
            'profile': 'apply-runner-' + target, 'engine': engine, 'revision': revision,
            'dependencies': [selected.parent.name],
        }, 'applied-lock.json')
        stage = run / 'inputs/published-lock'
        publication_attempted = False
        try:
            with run_lock(root):
                facts = read_record(selected)
                content = require_regular_file(selected.parent / 'candidate.lock', 'apply the staged runner lock')
                digest = hashlib.sha256(content).hexdigest()
                if digest != facts['sha256']:
                    raise ValueError('Cannot apply the runner lock: its retained candidate differs from the completed output')
                if stage.parent.stat().st_dev != lock.parent.stat().st_dev:
                    raise ValueError('Cannot apply the runner lock atomically: tmp and the target must share a filesystem')
                original_intent = intent.read_bytes()
                stage.write_bytes(content)
                stage.chmod(0o644)
                check_lock(root, target, stage)
                if intent.read_bytes() != original_intent:
                    raise ValueError('Cannot apply the runner lock: the family dependency intent changed during validation')
                publication_attempted = True
                os.replace(stage, lock)
            write_record(run / 'applied-lock.json', {'sha256': digest})
            complete_run(root, run, None, 'success')
        except Exception as error:
            if not publication_attempted:
                try:
                    complete_run(root, run, {'exit_status': 1}, 'failure')
                except Exception as receipt_error:
                    error.add_note(f'Could not record the settled apply failure: {receipt_error}')
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('target', choices=['cpu-x86_64'])
    parser.add_argument('engine')
    parser.add_argument('revision')
    args = parser.parse_args()
    apply_staged(args.root, args.target, args.engine, args.revision)
