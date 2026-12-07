"""Keep provider package assembly bound to its selected environment."""

from pathlib import Path
import unittest


ROOT = Path(__file__).parents[2]


class NmrpeakProviderImageTests(unittest.TestCase):
    """Check the real provider target and installed product entrypoint."""

    def test_provider_target_selects_the_complete_project_environment(self) -> None:
        declarations = (ROOT / "compose/images.yaml").read_text()
        project = (ROOT / "pyproject.toml").read_text()

        self.assertIn("image: numpde/nmrpeak-provider:local", declarations)
        self.assertIn("project: ../pyproject.toml", declarations)
        self.assertIn("lock: ../wheelhouse.lock", declarations)
        self.assertIn('"provider-core[api]==0.15.10"', project)

    def test_recipe_copies_the_complete_local_product_into_shared_environment(self) -> None:
        dockerfile = (ROOT / "containers/provider/Dockerfile").read_text()

        self.assertIn("FROM environment AS provider", dockerfile)
        self.assertIn("ENV PROVIDER_CORE_IN_CONTAINER=1", dockerfile)
        self.assertIn("COPY nmrpeak_provider/ /usr/local/lib/python3.14/site-packages/nmrpeak_provider/", dockerfile)
        self.assertNotIn("pip install", dockerfile)
        self.assertIn("nmrpeak_provider.provider_main", dockerfile)
        self.assertIn('ENTRYPOINT ["python", "-m", "nmrpeak_provider.provider_main"]', dockerfile)
        self.assertNotIn("requirements.lock", dockerfile)
        self.assertNotIn("provider-core-api.lock", dockerfile)
        self.assertNotIn("make/bootstrap/acquisition/", (ROOT / "containers/provider/image-inputs.txt").read_text())


if __name__ == "__main__":
    unittest.main()
