"""Exercise test publication and held capture through the real shell caller."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]


class OfflineTestOwnerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.repository = Path(self.temporary.name)
        for relative in (
            "scripts/container-test.sh", "scripts/image-operation-lock.sh",
            "make/bootstrap/acquisition/tools/work.py",
            "make/bootstrap/acquisition/tools/inference_native.sh",
        ):
            destination = self.repository / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, destination)
        subprocess.run(["git", "init", "-q", str(self.repository)], check=True)
        subprocess.run(["git", "-C", str(self.repository), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "fixture"], check=True)
        acquisition = self.repository / "make/bootstrap/acquisition/acquisition_tool"
        acquisition.mkdir()
        (acquisition / "source_update.py").write_text("# Fixture grants only; no real SDK admission claim.\n")
        (acquisition / "owner.sh").write_text('''
acquisition_scope() {
    local receipt
    while [[ $1 != -- ]]; do
        [[ $1 != --retired-receipt ]] || receipt=$2
        shift 2
    done
    shift
    [[ $SCOPE_MODE != before-callback ]] || return 2
    "$@"
    [[ $SCOPE_MODE == missing-receipt ]] || printf 'retired\\n' > "$receipt"
    [[ $SCOPE_MODE != retired-failure ]] || return 5
}
acquisition_compose_worker() { printf -v "$2" '%s' 0; }
''')
        (self.repository / "make/test.py").write_text('''
import json, os, pathlib, subprocess, sys
if sys.argv[1] == 'capture':
    run = pathlib.Path(sys.argv[3])
    if os.environ.get('HOLD_CAPTURE'):
        child = subprocess.Popen([sys.executable, '-c',
            "import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
            "exec('while not p.exists(): time.sleep(0.01)')", os.environ['RELEASE_CAPTURE']])
        pathlib.Path(os.environ['CAPTURE_PID']).write_text(str(child.pid))
        child.wait()
    (run / 'inputs/repository').mkdir()
    (run / 'tests.json').write_text(json.dumps({'snapshot': 'fixture'}))
else:
    pathlib.Path(sys.argv[3]).write_text('fixture caller')
''')

    def launch(self, mode, **extra):
        return subprocess.Popen(
            ["bash", str(self.repository / "scripts/container-test.sh"),
             str(self.repository), "fixture-image", "unit"],
            cwd=self.repository,
            env={**os.environ, "NMRPEAK_DOCKER_HOST": "unix:///fixture.sock",
                 "NMRPEAK_TEST_PATTERN": "", "SCOPE_MODE": mode, **extra},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def record(self):
        directories = list((self.repository / "tmp").glob("*_test*"))
        self.assertEqual(1, len(directories))
        return directories[0]

    def test_failure_before_scope_callback_is_terminal_without_receipt(self):
        with self.launch("before-callback") as operation:
            output, _ = operation.communicate(timeout=20)
        self.assertEqual(2, operation.returncode, output)
        retained = self.record()
        self.assertTrue(retained.name.endswith(".failed"))
        self.assertFalse((retained / "inputs/retired").exists())
        self.assertTrue((retained / "inputs/repository").is_dir())

    def test_retired_failure_is_terminal_but_missing_receipt_stays_unfinished(self):
        for mode, suffix, status in (("retired-failure", ".failed", 5),
                                     ("missing-receipt", ".in-progress", 1)):
            with self.subTest(mode=mode):
                with self.launch(mode) as operation:
                    output, _ = operation.communicate(timeout=20)
                self.assertEqual(status, operation.returncode, output)
                retained = self.record()
                self.assertTrue(retained.name.endswith(suffix))
                self.assertTrue((retained / "inputs/repository").is_dir())
                if mode == "retired-failure":
                    self.assertEqual(5, json.loads((retained / "tests.json").read_text())["exit_status"])
                shutil.rmtree(retained)

    def test_cancelled_capture_joins_its_child_before_publishing_failure(self):
        marker = self.repository / "capture.pid"
        release = self.repository / "release"
        with self.launch("missing-receipt", HOLD_CAPTURE="1", CAPTURE_PID=str(marker),
                         RELEASE_CAPTURE=str(release)) as operation:
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists())
                child = int(marker.read_text())
                operation.send_signal(signal.SIGTERM)
                # The held child must survive beyond a one-second client grace.
                time.sleep(1.1)
                self.assertIsNone(operation.poll())
                os.kill(child, 0)
                self.assertTrue(self.record().name.endswith(".in-progress"))
            finally:
                release.touch()
                output, _ = operation.communicate(timeout=20)
        self.assertEqual(143, operation.returncode, output)
        self.assertTrue(self.record().name.endswith(".failed"))
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        self.assertFalse((self.record() / "inputs/case-1.yml").exists())


if __name__ == "__main__":
    unittest.main()
