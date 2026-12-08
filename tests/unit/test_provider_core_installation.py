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
        lock = json.loads((Path(__file__).resolve().parents[2] / "wheelhouse.lock").read_text())
        pins = [
            package["version"]
            for package in lock["resolution"]["packages"]
            if package["name"] == "provider-core"
        ]
        self.assertEqual(len(pins), 1, "The runtime lock must contain exactly one provider-core pin")
        self.assertEqual(installed.version, pins[0])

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
