"""Keep scientific comparisons and shutdown admission tied to retained evidence."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

lane_specification = importlib.util.spec_from_file_location(
    "scientific_service_lane",
    Path(__file__).parents[2] / "scripts/scientific-service-test.py",
)

scientific_lane = importlib.util.module_from_spec(lane_specification)

lane_specification.loader.exec_module(scientific_lane)


class ScientificEvidenceTests(unittest.TestCase):
    """Exercise domain evidence without duplicating the shared resource owner."""

    def evidence(self) -> scientific_lane.ScientificEvidence:
        run = Path(self.enterContext(tempfile.TemporaryDirectory()))

        scientific_lane.write_record(
            run / "campaign.json",
            {
                "environment": {},
                "baseline_directory": "",
                "kind": "normal",
                "family": "",
                "startup_fault": None,
                "active_fault": None,
                "idle_fault": None,
            },
        )

        return scientific_lane.ScientificEvidence(run)

    def test_distinct_clock_namespaces_with_common_boot_and_monotonic_offset_are_comparable(self) -> None:
        original_clock = {
            "time_namespace": "time:[1]",
            "boot_id": "same",
            "offsets": "monotonic 0 0\n"
                "boottime 0 0\n",
        }

        peer_clock = {
            "time_namespace": "time:[2]",
            "boot_id": "same",
            "offsets": "monotonic 0 0\n"
                "boottime 10 0\n",
        }

        scientific_lane.ScientificEvidence.require_comparable_clocks(original_clock, peer_clock)

        for incompatible_clock in (
            peer_clock | {"boot_id": "other"},
            peer_clock | {"offsets": "monotonic 1 0\n"},
        ):
            with self.assertRaises(AssertionError):
                scientific_lane.ScientificEvidence.require_comparable_clocks(original_clock, incompatible_clock)

    def test_overhead_baseline_rejects_a_different_resource_profile_before_reading_inputs(self) -> None:
        evidence = self.evidence()
        baseline = {"services": {role: {"cpus": 4} for role in ("provider", "hf-runner", "chf-runner")}}
        current = {"services": {role: {"cpus": 4} for role in ("provider", "hf-runner", "chf-runner")}}
        current["services"]["hf-runner"]["cpus"] = 8
        evidence.peer_file = Mock()
        evidence.baseline_directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

        scientific_lane.write_record(evidence.baseline_directory / "compose.json", baseline)

        with self.assertRaises(AssertionError):
            evidence.verify_baseline_profile(current, {})

        evidence.peer_file.assert_not_called()

    def test_shutdown_admission_requires_provider_exit_and_released_scientific_workers_and_scratch(self) -> None:
        evidence = self.evidence()
        run = evidence.output

        scientific_lane.write_record(run / "stopped.json", {"provider": {"State": {"ExitCode": 0, "Running": False}}})

        for role in ("hf-runner", "chf-runner"):
            scientific_lane.write_record(run / ("observed-stop-" + role + ".json"), {"workers": [], "scratch": []})

        scientific_lane.admission(run, "stop")

        for provider_state in ({"ExitCode": 1, "Running": False}, {"ExitCode": 0, "Running": True}):
            scientific_lane.write_record(run / "stopped.json", {"provider": {"State": provider_state}})

            with self.assertRaises(AssertionError):
                scientific_lane.admission(run, "stop")

        scientific_lane.write_record(run / "stopped.json", {"provider": {"State": {"ExitCode": 0, "Running": False}}})

        for role in ("hf-runner", "chf-runner"):
            for remaining in ("workers", "scratch"):
                with self.subTest(role=role, remaining=remaining):
                    observation = {"workers": [], "scratch": []}
                    observation[remaining] = ["original-scientific-resource"]

                    scientific_lane.write_record(run / ("observed-stop-" + role + ".json"), observation)

                    with self.assertRaises(AssertionError):
                        scientific_lane.admission(run, "stop")

                    scientific_lane.write_record(
                        run / ("observed-stop-" + role + ".json"),
                        {"workers": [], "scratch": []}
                    )
