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


if __name__ == "__main__":
    unittest.main()
