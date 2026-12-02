"""Apply only the exact retained candidate while source and artifact owners exclude races."""

import fcntl
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from make.lock import apply_staged
from make.bootstrap.acquisition.tools.work import allocate_run, complete_run, write_record
from repository_checks.nmrpeak_lock import check_lock

ROOT = Path(__file__).resolve().parents[2]
TARGET = 'cpu-x86_64'
ENGINE = 'unix:///fixture.sock'


class StagedRunnerLockTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = self.root / f'families/nmrpeak/targets/{TARGET}/requirements.lock'
        self.lock.parent.mkdir(parents=True)
        self.intent = self.root / 'families/nmrpeak/pyproject.toml'
        shutil.copyfile(ROOT / self.intent.relative_to(self.root), self.intent)
        shutil.copyfile(ROOT / self.lock.relative_to(self.root), self.lock)
        self.original = self.lock.read_bytes()

    def candidate(self, comment):
        content = self.original + ('    # ' + comment + '\n').encode()
        run = allocate_run(self.root, 'lock', {
            'profile': 'runner-' + TARGET, 'engine': ENGINE, 'revision': 'a' * 40, 'dependencies': []
        }, 'runner-lock.json')
        (run / 'candidate.lock').write_bytes(content)
        write_record(run / 'runner-lock.json', {'candidate': 'candidate.lock', 'sha256': hashlib.sha256(content).hexdigest()})
        complete_run(self.root, run, None, 'success')
        return run.with_name(run.name.removesuffix('.in-progress')), content

    def test_real_stage_adapter_retains_actual_candidate_and_uncertain_worker_inputs(self):
        for relative in ('scripts/runner-lock.sh', 'scripts/image-operation-lock.sh',
                         'scripts/network-interface.sh', 'make/bootstrap/acquisition/tools/work.py', 'repository_checks/nmrpeak_lock.py',
                         'containers/runner-lock/seed-and-compile.sh',
                         f'families/nmrpeak/targets/{TARGET}/Dockerfile.lock',
                         f'families/nmrpeak/targets/{TARGET}/Dockerfile.lock.dockerignore'):
            target = self.root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        acquisition = self.root / 'make/bootstrap/acquisition/acquisition_tool'
        acquisition.mkdir(parents=True)
        (acquisition / 'source_update.py').write_text('# Verified SDK boundary double.\n')
        (acquisition / 'owner.sh').write_text(
            'acquisition_project_ids() {\n'
            '  [[ "$2" == 2 && "$3" == "unix:///fixture.sock" ]] || return 92\n'
            '  local -n result=$1; result=(0 0)\n'
            '  [[ ${FAKE_MAPPING_UNSETTLED:-0} == 1 ]] || printf "retired\\n" > "$5"\n'
            '  return "${FAKE_MAPPING_STATUS:-0}"\n'
            '}\n'
        )
        binary = self.root / 'bin/docker'
        binary.parent.mkdir()
        binary.write_text('#!/bin/sh\nshift 2\ncase "$1" in\n'
                          'build) exit 0;;\nrun) case " $* " in *" --user 0:0 "*) ;; *) exit 91;; esac; cat "$FAKE_LOCK_SOURCE"; exit "${FAKE_RUN_STATUS:-0}";;\n'
                          '*) exit 90;;\nesac\n')
        binary.chmod(0o755)
        environment = os.environ | {
            'PATH': str(binary.parent) + ':' + str(Path(sys.executable).parent) + ':/usr/bin:/bin',
            'BASH_FUNC_git%%': '() { printf "%040d\\n" 1; }',
            'NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN': 'command line',
            'NMRPEAK_NETWORK_INTERFACE_INPUT': 'system', 'NMRPEAK_DOCKER_HOST': ENGINE,
            'FAKE_LOCK_SOURCE': str(self.lock),
        }
        command = ['bash', str(self.root / 'scripts/runner-lock.sh'), 'stage', TARGET]
        result = subprocess.run(command, cwd=self.root, env=environment, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        run, = (self.root / 'tmp').glob('*_lock')
        self.assertEqual((run / 'candidate.lock').read_bytes(), self.original)
        self.assertEqual(json.loads((run / 'runner-lock.json').read_text())['outcome'], 'success')
        failed = subprocess.run(command, cwd=self.root, env=environment | {'FAKE_RUN_STATUS': '23'},
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(failed.returncode, 23, failed.stderr)
        unfinished, = (self.root / 'tmp').glob('*.in-progress')
        self.assertTrue((unfinished / 'inputs/pyproject.toml').is_file())
        self.assertEqual(self.lock.read_bytes(), self.original)
        for unsettled in (False, True):
            with self.subTest(mapping_unsettled=unsettled):
                before = set((self.root / 'tmp').iterdir())
                result = subprocess.run(command, cwd=self.root, env=environment | {
                    'FAKE_MAPPING_STATUS': '41', 'FAKE_MAPPING_UNSETTLED': str(int(unsettled)),
                }, capture_output=True, text=True, timeout=10)
                self.assertEqual(2 if unsettled else 41, result.returncode, result.stderr)
                created, = set((self.root / 'tmp').iterdir()) - before
                self.assertTrue(created.name.endswith('.in-progress' if unsettled else '.failed'))
                self.assertEqual(self.original, self.lock.read_bytes())

    def test_apply_uses_latest_actual_output_and_retains_its_dependency(self):
        self.candidate('older')
        selected, content = self.candidate('selected')
        apply_staged(self.root, TARGET, ENGINE, 'b' * 40)
        self.assertEqual(self.lock.read_bytes(), content)
        self.assertEqual(self.lock.stat().st_mode & 0o777, 0o644)
        applied, = (self.root / 'tmp').glob('*_prepare')
        request = json.loads((applied / 'inputs/request.json').read_text())
        self.assertEqual(request['dependencies'], [selected.name])
        self.assertEqual(json.loads((applied / 'applied-lock.json').read_text())['outcome'], 'success')

    def test_changed_completed_candidate_refuses_without_replacing_current_lock(self):
        selected, content = self.candidate('selected')
        (selected / 'candidate.lock').write_bytes(content + b'# tampered\n')
        with self.assertRaisesRegex(ValueError, 'differs from the completed output'):
            apply_staged(self.root, TARGET, ENGINE, 'b' * 40)
        self.assertEqual(self.lock.read_bytes(), self.original)
        self.assertTrue(list((self.root / "tmp").glob("*.failed")))
        self.assertFalse(list((self.root / "tmp").glob("*.in-progress")))

    def test_intent_edit_during_validation_refuses_publication(self):
        self.candidate('selected')
        def edit_intent(*args):
            check_lock(*args)
            self.intent.write_bytes(self.intent.read_bytes() + b'\n')
        with patch('make.lock.check_lock', side_effect=edit_intent), self.assertRaisesRegex(ValueError, 'intent changed'):
            apply_staged(self.root, TARGET, ENGINE, 'b' * 40)
        self.assertEqual(self.lock.read_bytes(), self.original)

    def test_busy_checkout_refuses_before_allocating_an_apply_run(self):
        self.candidate('selected')
        before = set((self.root / 'tmp').iterdir())
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH)
            with self.assertRaisesRegex(RuntimeError, 'another build or deployment is active'):
                apply_staged(self.root, TARGET, ENGINE, 'b' * 40)
        finally:
            os.close(descriptor)
        self.assertEqual(set((self.root / 'tmp').iterdir()), before)
        self.assertEqual(self.lock.read_bytes(), self.original)
