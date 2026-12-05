"""Keep NMRPeak benchmark measurement, input and report contracts."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmark_tools import host, report, worker


class BenchmarkTests(unittest.TestCase):
    """Check domain measurements and comparison evidence without a GPU."""

    def test_host_inventory_rejects_malformed_and_duplicate_devices(self) -> None:
        uuid = "GPU-75078110-7bdd-beaa-2195-2ba33a555cd7"
        row = f"{uuid}, Example GPU, 0000:01:00.0, 24576, 590.44\n"

        with patch.object(
            host.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, stdout=row),
        ):
            self.assertEqual(host.devices()[0]["uuid"], uuid)

        for contents in ("malformed row\n", row + row):
            with (
                self.subTest(contents=contents),
                patch.object(
                    host.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=contents),
                ),
                self.assertRaises(ValueError),
            ):
                host.devices()

    def test_measurement_waits_for_gpu_before_and_after_the_operation(self) -> None:
        calls = []

        with patch.object(worker.time, "perf_counter", side_effect=[10, 13]):
            (value, seconds) = worker.measured(
                lambda: calls.append("generate") or ["CCO"],
                lambda: calls.append("sync"),
            )

        self.assertEqual(calls, ["sync", "generate", "sync"])
        self.assertEqual((value, seconds), (["CCO"], 3))

    def test_event_stream_is_separate_from_upstream_stdout(self) -> None:
        import io

        events = io.StringIO()
        upstream = io.StringIO()

        with patch.object(worker, "_EVENTS", events), patch("sys.stdout", upstream):
            sys.stdout.write("fused_layer_norm is not installed\n")
            worker.emit("complete")

        self.assertEqual(json.loads(events.getvalue()), {"type": "complete"})
        self.assertIn("fused_layer_norm", upstream.getvalue())

    def test_corpus_uses_the_admitted_hf_and_chf_wire_inputs(self) -> None:
        from nmrpeak_provider.chf_binding import parse_chf_runner_input
        from nmrpeak_provider.hf_binding import parse_hf_runner_input

        corpus = json.loads((Path(__file__).parents[2] / "benchmark_tools/cases.json").read_text())
        peak_counts = []

        for case in corpus["cases"]:
            hf_input = parse_hf_runner_input(case["inputs"]["hf"])
            chf_input = parse_chf_runner_input(case["inputs"]["chf"])

            self.assertEqual(hf_input.proton_peaks, chf_input.proton_peaks)
            peak_counts.append(len(hf_input.proton_peaks))

        self.assertEqual(peak_counts, sorted(set(peak_counts)))

    def test_report_separates_ranked_agreement_from_molecular_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            manifest = self.fixture(directory)
            summary = report.write_report(directory, manifest)
            comparison = summary["comparisons"][0]

            self.assertEqual(summary["status"], "complete")
            self.assertEqual(comparison["median_speed_ratio"], 2)
            self.assertEqual(comparison["output_pairs"], [{"ranked_equal": False, "molecule_overlap": 1}])
            self.assertIn("15 input tokens", (directory / "comparison.md").read_text())
            self.assertIn("first actual generation", (directory / "comparison.md").read_text())

    def test_missing_outputs_or_truncated_logs_never_report_complete(self) -> None:
        for (missing_output, malformed_log) in ((True, False), (False, True)):
            with (
                self.subTest(missing_output=missing_output, malformed_log=malformed_log),
                tempfile.TemporaryDirectory() as temporary,
            ):
                directory = Path(temporary)
                manifest = self.fixture(directory, missing_output=missing_output, malformed_log=malformed_log)

                self.assertEqual(report.write_report(directory, manifest)["status"], "incomplete")
                self.assertTrue((directory / "measurements.jsonl").exists())

    def fixture(
        self,
        directory: Path,
        *,
        missing_output: bool = False,
        malformed_log: bool = False
    ) -> dict[str, object]:
        """Build one retained comparison containing an actual CPU/GPU pair."""

        manifest: dict[str, object] = {
            "source_revision": "a" * 40,
            "status": "complete",
            "repetitions": 1,
            "cases": ["small"],
            "runs": [],
        }

        log_directory = directory / "logs"

        log_directory.mkdir()

        for (device, seconds, candidates) in (
            ("cpu", 4, ["CCO"]),
            ("GPU-75078110-7bdd-beaa-2195-2ba33a555cd7", 2, ["OCC"]),
        ):
            run_id = f"hf-{device}"

            manifest["runs"].append(
                {
                    "id": run_id,
                    "lane": "hf",
                    "device": device,
                    "exit_code": 0,
                    "image_id": "sha256:" + "b" * 64,
                }
            )

            rows = [
                {"type": "load", "model_load_and_transfer_seconds": 1},
                {"type": "case", "case": "small", "input_tokens": 15},
                {
                    "type": "measurement",
                    "case": "small",
                    "phase": "measured",
                    "repetition": 0,
                    "elapsed_seconds": seconds,
                    "first_generation": True,
                    "process_peak_rss_bytes": 1024,
                    "gpu_peak_allocated_bytes": None,
                    "gpu_peak_reserved_bytes": None,
                },
            ]

            if not missing_output:
                rows.append(
                    {
                        "type": "output",
                        "case": "small",
                        "phase": "measured",
                        "repetition": 0,
                        "candidates": candidates,
                        "canonical_smiles": ["CCO"],
                        "valid_count": 1,
                        "candidate_characters": [3],
                    }
                )

            rows.append({"type": "complete"})
            content = "".join((json.dumps(row) + "\n") for row in rows)

            if malformed_log:
                content += '{"type":'

            (log_directory / f"{run_id}.jsonl").write_text(content)

        return manifest


if __name__ == "__main__":
    unittest.main()
