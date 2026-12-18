"""Qualify the installed SDK boundary used by the contained provider runtime."""

from importlib import import_module
from importlib.metadata import distribution
import json
from pathlib import Path
import subprocess
import sys
import unittest


class ProviderCoreInstallationTests(unittest.TestCase):
    def test_supported_python_imports_the_released_sdk_from_installed_dependencies(self):
        self.assertGreaterEqual(sys.version_info[:2], (3, 14))
        installed = distribution("provider-core")
        repository = Path(__file__).resolve().parents[2]
        installed_hash = json.loads(installed.read_text("direct_url.json"))["archive_info"]["hashes"]["sha256"]

        for lock_path in (repository / "wheelhouse.lock", repository / "families/nmrpeak/targets/cpu-x86_64/wheelhouse.lock"):
            with self.subTest(lock_path=lock_path):
                resolution = json.loads(lock_path.read_text())["resolution"]
                (sdk,) = (entry for entry in resolution["packages"] if entry["name"] == "provider-core")
                (wheel,) = sdk["wheels"]

                self.assertEqual(sdk["version"], installed.version)
                self.assertEqual(wheel["hashes"]["sha256"], installed_hash)

        import provider_core

        for module in ("analysis", "controller", "delivery_client", "runner_session"):
            import_module("provider_core." + module)

        self.assertEqual(
            Path(provider_core.__file__).resolve(),
            installed.locate_file("provider_core/__init__.py").resolve(),
            "The imported SDK must belong to the installed release",
        )
        checked = subprocess.run(
            (sys.executable, "-m", "pip", "check"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(checked.returncode, 0, checked.stdout)
