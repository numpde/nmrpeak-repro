"""Select an explicit local SDK candidate without a release or network fallback."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from repository_checks.image_wheel_report import LOCKS, report


class ProviderCoreCandidateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.pool = self.root / "source", self.root / "pool"
        (self.source / "dependencies").mkdir(parents=True)
        self.pool.mkdir()
        self.wheel = self.pool / "provider_core-0.6.20-py3-none-any.whl"
        with zipfile.ZipFile(self.wheel, "w") as wheel:
            wheel.writestr("provider_core-0.6.20.dist-info/METADATA",
                           "Metadata-Version: 2.1\nName: provider-core\nVersion: 0.6.20\n")
            wheel.writestr("provider_core-0.6.20.dist-info/WHEEL",
                           "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            wheel.writestr("provider_core-0.6.20.dist-info/RECORD", "")
        self.digest = sha256(self.wheel.read_bytes()).hexdigest()
        (self.source / "requirements.lock").write_text(
            "-c dependencies/provider-core-source.txt\n-r dependencies/provider-core-api.lock\n")
        (self.source / "dependencies/provider-core-api.lock").write_text(
            f"provider-core==0.6.20 --hash=sha256:{self.digest}\n")
        (self.source / "dependencies/provider-core-source.txt").write_text(
            f"provider-core @ file:///wheelhouse/{self.wheel.name} --hash=sha256:{self.digest}\n")
        self.hashes = [sha256((self.source / name).read_bytes()).hexdigest() for name in LOCKS["provider"]]

    def test_local_candidate_selects_exact_bytes(self):
        result = json.loads(report(self.source, self.pool, self.hashes, "provider"))
        selected, = result["install"]
        self.assertEqual(selected["metadata"]["version"], "0.6.20")
        self.assertEqual(selected["download_info"]["url"], self.wheel.as_uri())
        self.assertEqual(selected["download_info"]["archive_info"]["hashes"]["sha256"], self.digest)

    def test_missing_local_candidate_never_selects_another_wheel(self):
        self.wheel.rename(self.pool / "provider_core-0.6.20-1other-py3-none-any.whl")
        with self.assertRaises(subprocess.CalledProcessError):
            report(self.source, self.pool, self.hashes, "provider")

    def test_changed_local_candidate_is_rejected(self):
        with zipfile.ZipFile(self.wheel, "a") as wheel:
            wheel.writestr("provider_core/changed.py", "changed = True\n")
        with self.assertRaises(subprocess.CalledProcessError):
            report(self.source, self.pool, self.hashes, "provider")

    def distinct_build_candidate(self):
        candidate = self.pool / "provider_core-0.6.20-1source-py3-none-any.whl"
        with zipfile.ZipFile(self.wheel) as original, zipfile.ZipFile(candidate, "w") as wheel:
            for name in original.namelist():
                data = original.read(name)
                if name.endswith("/WHEEL"):
                    data += b"Build: 1source\n"
                wheel.writestr(name, data)
        digest = sha256(candidate.read_bytes()).hexdigest()
        (self.source / "dependencies/provider-core-source.txt").write_text(
            f"provider-core @ file:///wheelhouse/{candidate.name} --hash=sha256:{digest}\n")
        (self.source / "dependencies/provider-core-api.lock").write_text(
            f"provider-core==0.6.20 --hash=sha256:{digest}\n")
        self.hashes = [sha256((self.source / name).read_bytes()).hexdigest() for name in LOCKS["provider"]]
        return candidate, digest

    def test_explicit_build_selects_new_bytes_without_overwriting_same_version(self):
        candidate, digest = self.distinct_build_candidate()
        selected, = json.loads(report(self.source, self.pool, self.hashes, "provider"))["install"]
        self.assertEqual(selected["download_info"]["url"], candidate.as_uri())
        self.assertEqual(selected["download_info"]["archive_info"]["hashes"]["sha256"], digest)
        self.assertEqual(sha256(self.wheel.read_bytes()).hexdigest(), self.digest)

    def test_missing_explicit_build_never_falls_back_to_same_version(self):
        candidate, _ = self.distinct_build_candidate()
        candidate.unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            report(self.source, self.pool, self.hashes, "provider")


if __name__ == "__main__":
    unittest.main()
