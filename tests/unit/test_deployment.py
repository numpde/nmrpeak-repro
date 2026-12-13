"""Keep Peak product admission bound to the shared deployment's exact images."""

import json
import tempfile
import unittest
from pathlib import Path

from make import deployment


class DeploymentAdmissionTests(unittest.TestCase):
    def fixture(self) -> tuple[dict, list[dict], Path]:
        inputs = Path(self.enterContext(tempfile.TemporaryDirectory()))

        services = {
            "provider": {
                "image": "peak/provider:local",
                "depends_on": {"hf-runner": {}, "chf-runner": {}},
                "command": ["--config", "/config/provider.toml"],
                "volumes": [],
            },
        }

        volumes = {}

        images = [
            {
                "id": "sha256:" + "a" * 64,
                "os": "linux",
                "architecture": "amd64",
                "user": "65532:65532",
                "labels": {"io.numpde.nmrpeak.provider.contract-id": "nmr.provider.http.v1"},
            }
        ]

        for (family, digit) in (("hf", "b"), ("chf", "c")):
            services[family + "-runner"] = {
                "image": "peak/" + family + ":local",
                "command": [],
                "volumes": [
                    {"type": "volume", "source": family + "-checkpoint", "target": "/checkpoint", "read_only": True},
                    {"type": "volume", "source": family + "-session", "target": "/run/nmrpeak"},
                ],
            }

            volumes[family + "-checkpoint"] = {"external": True, "name": "checkpoint-" + family}
            volumes[family + "-session"] = {"external": True, "name": "session-" + family}

            images.append(
                {
                    "id": "sha256:" + digit * 64,
                    "os": "linux",
                    "architecture": "amd64",
                    "user": "65532:65532",
                    "labels": {
                        "io.numpde.nmrpeak.runner.ref": "nmrpeak_" + family + "_v1",
                        "io.numpde.nmrpeak.runner.contract-id": "nmrpeak.contribution." + family + ".v1",
                        "io.numpde.nmrpeak.runner.target": "cpu-x86_64",
                    },
                }
            )

        for service in services.values():
            service.update(network_mode="none", read_only=True, user="65532:65532")

        admitted = {
            "services": {
                role: {"reference": service["image"], "profile": role, "image": image["id"]}
                for ((role, service), image) in zip(services.items(), images, strict=True)
            },
        }

        (inputs / "image-selection").mkdir()
        (inputs / "image-selection/deployment.json").write_text(json.dumps(admitted, sort_keys=True))

        return ({"services": services, "volumes": volumes}, images, inputs)

    def prepare(self, rendered, images, inputs):
        image_facts_path = inputs / 'image-facts.json'

        image_facts_path.write_text(
            json.dumps(
                {
                    service['image']: image
                    for (service, image) in zip(rendered['services'].values(), images, strict=True)
                }
            )
        )

        deployment.prepare_probes(rendered, image_facts_path, inputs)

    def test_probes_use_admitted_ids_and_preserve_only_readonly_checkpoint_grants(self) -> None:
        (rendered, images, inputs) = self.fixture()

        deployment.probe_images(rendered, inputs)
        self.prepare(rendered, images, inputs)
        self.assertFalse((inputs / "selected-images.json").exists())

        for (role, image) in zip(rendered["services"], images, strict=True):
            self.assertEqual(image["id"].encode() + b"\0", (inputs / (role + ".image")).read_bytes())
            grants = (inputs / (role + ".grants")).read_bytes().decode().split("\0")

            self.assertIn("NMRPEAK_IMAGE_ID=" + image["id"], grants)

            if role != "provider":
                family = role.removesuffix("-runner")

                self.assertIn(
                    "type=volume,src=checkpoint-" + family + ",dst=/checkpoint,readonly,volume-nocopy",
                    grants
                )

                self.assertFalse(any(("session-" in grant) for grant in grants))

    def test_wrong_architecture_or_product_contract_refuses(self) -> None:
        for change in ("architecture", "provider-contract", "runner-contract", "writable-checkpoint"):
            with self.subTest(change=change):
                (rendered, images, inputs) = self.fixture()

                if change == "architecture":
                    images[0]["architecture"] = "arm64"
                elif change == "provider-contract":
                    images[0]["labels"] = None
                elif change == "runner-contract":
                    images[1]["labels"]["io.numpde.nmrpeak.runner.target"] = "gpu"
                else:
                    rendered["services"]["hf-runner"]["volumes"][0]["read_only"] = False

                with self.assertRaises(ValueError):
                    self.prepare(rendered, images, inputs)

    def test_missing_admitted_role_refuses_without_a_local_build_history(self) -> None:
        (rendered, images, inputs) = self.fixture()
        selection_path = inputs / "image-selection/deployment.json"
        admitted = json.loads(selection_path.read_text())

        del admitted["services"]["chf-runner"]
        selection_path.write_text(json.dumps(admitted))

        with self.assertRaisesRegex(ValueError, "admitted images do not cover"):
            self.prepare(rendered, images, inputs)
