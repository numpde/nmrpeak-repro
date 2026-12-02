"""Admit exact role inputs before any deployment stop, independent of Git history."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from make import runtime
from make.bootstrap.acquisition.tools.work import RUN_NAME


class PreflightReached(Exception):
    pass


class RuntimeImageAuthorityTests(unittest.TestCase):
    def images(self):
        values = []
        for role, digit in (("provider", "1"), ("hf", "2"), ("chf", "3")):
            labels = {
                "org.opencontainers.image.revision": "a" * 40,
                "io.numpde.nmrpeak.image.input-id": "sha256:" + digit * 64,
            }
            if role == "provider":
                labels["io.numpde.nmrpeak.provider.contract-id"] = "nmr.provider.http.v1"
            else:
                labels.update({
                    "io.numpde.nmrpeak.runner.ref": "nmrpeak_" + role + "_v1",
                    "io.numpde.nmrpeak.runner.contract-id": "nmrpeak.contribution." + role + ".v1",
                    "io.numpde.nmrpeak.runner.target": "cpu-x86_64",
                })
            values.append({"Id": "image-" + role, "Config": {"Labels": labels},
                           "Os": "linux", "Architecture": "amd64"})
        return values

    def admit(self, images, expected_failure):
        commands = []
        inputs = {"provider": "1", "nmrpeak_hf_v1": "2", "nmrpeak_chf_v1": "3"}

        def materialize(root, revision, destination, role):
            self.assertEqual("b" * 40, revision)
            self.assertTrue(destination.is_dir())
            self.assertIsNone(RUN_NAME.fullmatch(destination.parent.name))
            return "sha256:" + inputs[role] * 64

        def command(arguments, **_):
            commands.append(arguments)
            if arguments == ["git", "rev-parse", "HEAD"]:
                return SimpleNamespace(stdout="b" * 40)
            if "inspect" in arguments:
                return SimpleNamespace(stdout=json.dumps(images))
            if "run" in arguments:
                raise PreflightReached()
            self.fail(f"Unexpected deployment effect: {arguments}")

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "deployments/localhost").mkdir(parents=True)
            with patch.object(runtime, "ROOT", root), patch.object(runtime, "materialize_image_context", side_effect=materialize):
                selected = runtime.Runtime("unix:///fixture", "localhost")
                selected.run = command
                selected.config = lambda: {"services": {
                    role: {"image": role, "command": ["provider"]}
                    for role in ("provider", "hf-runner", "chf-runner")
                }}
                selected.containers = lambda _plan: [{
                    "Id": "incumbent", "Config": {"Labels": {"com.docker.compose.service": "provider"}},
                }]
                with self.assertRaises(expected_failure):
                    selected._up()
                self.assertEqual([], list((root / "tmp").iterdir()))
        self.assertFalse(any("stop" in invocation for invocation in commands))
        return commands

    def test_unchanged_role_inputs_survive_an_unrelated_commit(self):
        commands = self.admit(self.images(), PreflightReached)
        self.assertTrue(any("run" in invocation for invocation in commands))

    def test_changed_or_wrong_role_images_refuse_before_preflight_or_stop(self):
        mutations = (
            (0, "io.numpde.nmrpeak.image.input-id", "sha256:" + "9" * 64),
            (0, "io.numpde.nmrpeak.provider.contract-id", "other"),
            (1, "io.numpde.nmrpeak.runner.ref", "nmrpeak_chf_v1"),
            (1, "io.numpde.nmrpeak.runner.contract-id", "other"),
            (2, "io.numpde.nmrpeak.runner.target", "benchmark-cu128"),
        )
        for index, label, value in mutations:
            with self.subTest(label=label):
                images = self.images()
                images[index]["Config"]["Labels"][label] = value
                commands = self.admit(images, RuntimeError)
                self.assertFalse(any("run" in invocation for invocation in commands))
        for field, value in (("Os", "windows"), ("Architecture", "arm64")):
            with self.subTest(field=field):
                images = self.images()
                images[1][field] = value
                commands = self.admit(images, RuntimeError)
                self.assertFalse(any("run" in invocation for invocation in commands))
