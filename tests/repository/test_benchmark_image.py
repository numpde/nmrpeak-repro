"""Keep the benchmark target and its scientific assembly explicit."""

from pathlib import Path
import unittest


ROOT = Path(__file__).parents[2]


class BenchmarkImageTests(unittest.TestCase):
    """Check benchmark environment selection and retained science admission."""

    def test_target_selects_complete_python312_cuda_environment(self) -> None:
        declarations = (ROOT / "compose/images.yaml").read_text()
        project = (ROOT / "families/nmrpeak/pyproject.toml").read_text()

        self.assertIn("image: nmrpeak-repro/benchmark:local", declarations)
        self.assertIn("lock: ../containers/benchmark/wheelhouse.lock", declarations)
        self.assertIn("base: *python312-image", declarations)
        self.assertIn("groups: [benchmark-cu128]", declarations)
        self.assertIn('"torch @ https://download-r2.pytorch.org/whl/cu128/', project)
        self.assertIn('"smirk==0.1.0"', project)

    def test_recipe_keeps_scientific_closure_and_has_no_local_installer(self) -> None:
        dockerfile = (ROOT / "containers/benchmark/Dockerfile").read_text()

        self.assertIn("FROM environment AS benchmark", dockerfile)
        self.assertIn("families/nmrpeak/source-closure.sha256", dockerfile)
        self.assertIn("families/nmrpeak/unicore-closure.sha256", dockerfile)
        self.assertIn("benchmark_tools.worker --help", dockerfile)
        self.assertIn('ENTRYPOINT ["python", "-m", "benchmark_tools.worker"]', dockerfile)
        self.assertNotIn("apt-get", dockerfile)
        self.assertNotIn("pip install", dockerfile)
        self.assertNotIn("make/bootstrap/acquisition/", (ROOT / "containers/benchmark/image-inputs.txt").read_text())


if __name__ == "__main__":
    unittest.main()
