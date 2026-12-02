"""The checked-in acquisition closure uses its independent reviewed source pin."""

from pathlib import Path
import json
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]


class AcquisitionSourceTests(unittest.TestCase):
    def test_checked_in_source_matches_the_reviewed_version(self):
        bundle = ROOT / 'make/bootstrap/acquisition'
        subprocess.run([sys.executable, '-I', '-S', '-B', str(bundle / 'acquisition_tool/source_update.py'),
                        'verify', '--source-dir', str(bundle)], check=True, capture_output=True)
        manifest = json.loads((bundle / 'acquisition-manifest.json').read_text())
        pin = json.loads((ROOT / 'make/bootstrap/release.json').read_text())
        self.assertEqual(manifest['release_version'], pin['version'])
