"""Admit exact role inputs before any deployment stop, independent of Git history."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from make import deployment
from make.bootstrap.acquisition.tools.work import RUN_NAME


class RuntimeImageAuthorityTests(unittest.TestCase):
    def images(self):
        values = []

        for (role, digit) in (("provider", "1"), ("hf", "2"), ("chf", "3")):
            labels = {
                "org.opencontainers.image.revision": "a" * 40,
                "io.numpde.nmrpeak.image.input-id": "sha256:" + digit * 64,
            }

            if role == "provider":
                labels["io.numpde.nmrpeak.provider.contract-id"] = "nmr.provider.http.v1"
            else:
                labels.update(
                    {
                        "io.numpde.nmrpeak.runner.ref": "nmrpeak_" + role + "_v1",
                        "io.numpde.nmrpeak.runner.contract-id": "nmrpeak.contribution." + role + ".v1",
                        "io.numpde.nmrpeak.runner.target": "cpu-x86_64",
                    }
                )

            values.append(
                {"id": "image-" + role, "labels": labels, "os": "linux", "architecture": "amd64", "user": "1000:1000"}
            )

        return values

    def admit(self, images, expected_failure=None):
        inputs = {"provider": "1", "nmrpeak_hf_v1": "2", "nmrpeak_chf_v1": "3"}

        def materialize(root, revision, destination, role):
            self.assertEqual("b" * 40, revision)
            self.assertTrue(destination.is_dir())
            self.assertIsNone(RUN_NAME.fullmatch(destination.parent.name))

            return "sha256:" + inputs[role] * 64

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            run = root / 'captured-run'

            (run / 'inputs').mkdir(parents=True)

            rendered = {
                'services': {
                    role: {'image': role, 'command': ['--config', '/config/provider.toml'], 'read_only': True}
                    for role in deployment.ROLES
                },
                'volumes': {'checkpoint': {'name': 'selected-checkpoint', 'external': True}},
            }

            configuration = root / 'config'

            configuration.mkdir()
            (configuration / 'provider.toml').write_text('[provider]\n')

            rendered['services']['provider']['volumes'] = [
                {
                    'type': 'bind',
                    'source': str(configuration),
                    'target': '/config',
                    'read_only': True,
                    'bind': {'create_host_path': False},
                },
            ]

            for role in ('hf-runner', 'chf-runner'):
                rendered['services'][role]['volumes'] = [
                    {'type': 'volume', 'source': 'checkpoint', 'target': '/checkpoint', 'read_only': True},
                    {'type': 'volume', 'source': 'runtime', 'target': '/run/nmrpeak'},
                ]

            with patch.object(deployment, 'materialize_image_context', side_effect=materialize):
                if expected_failure is not None:
                    with self.assertRaises(expected_failure):
                        deployment.prepare(root, rendered, images, run, 'b' * 40)

                    return

                deployment.prepare(root, rendered, images, run, 'b' * 40)

            for role in deployment.ROLES:
                self.assertEqual(
                    images[deployment.ROLES.index(role)]['id'].encode() + b'\0',
                    (run / 'inputs' / f'{role}.image').read_bytes(),
                )

            self.assertEqual(
                b'--config\0/config/provider.toml\0--check-config\0',
                (run / 'inputs/provider.application').read_bytes()
            )

            self.assertIn(
                f'type=bind,src={configuration},dst=/config,readonly'.encode(),
                (run / 'inputs/provider.grants').read_bytes(),
            )

            for role in ('hf-runner', 'chf-runner'):
                grants = (run / 'inputs' / f'{role}.grants').read_bytes()

                self.assertIn(b'type=volume,src=selected-checkpoint,dst=/checkpoint,readonly,volume-nocopy', grants)
                self.assertNotIn(b'/run/nmrpeak', grants)
                self.assertEqual(b'selected-checkpoint\0', (run / 'inputs' / f'{role}.volumes').read_bytes())

    def test_unchanged_role_inputs_survive_an_unrelated_commit(self):
        self.admit(self.images())

    def test_changed_or_wrong_role_images_refuse_probe_preparation(self):
        mutations = (
            (0, "io.numpde.nmrpeak.image.input-id", "sha256:" + "9" * 64),
            (0, "io.numpde.nmrpeak.provider.contract-id", "other"),
            (1, "io.numpde.nmrpeak.runner.ref", "nmrpeak_chf_v1"),
            (1, "io.numpde.nmrpeak.runner.contract-id", "other"),
            (2, "io.numpde.nmrpeak.runner.target", "benchmark-cu128"),
        )

        for (index, label, value) in mutations:
            with self.subTest(label=label):
                images = self.images()
                images[index]["labels"][label] = value

                self.admit(images, RuntimeError)

        for (field, value) in (("os", "windows"), ("architecture", "arm64")):
            with self.subTest(field=field):
                images = self.images()
                images[1][field] = value

                self.admit(images, RuntimeError)
