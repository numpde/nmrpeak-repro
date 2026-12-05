# Copyright (c) 2026 NMRPeak contributors.
"""Prepare and summarize one retained NMRPeak benchmark operation."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil

from benchmark_tools.host import activity, devices, system_metadata
from benchmark_tools.report import write_report


IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
REVISION = re.compile(r"[0-9a-f]{40}\Z")
GPU_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
IMAGE_PROFILES = {"hf-runner", "chf-runner", "benchmark"}
MAX_CPU_THREADS = 8

IMAGE_FACTS = {
    "hf-runner": ("nmrpeak_hf_v1", "cpu-x86_64"),
    "chf-runner": ("nmrpeak_chf_v1", "cpu-x86_64"),
    "benchmark": ("benchmark", None),
}


def parse_named_arguments(*, named_options: list[str], argument_kind: str) -> dict[str, str]:
    """Parse unique NAME=VALUE arguments without silently replacing one."""

    named_values: dict[str, str] = {}

    for named_option in named_options:
        (selection_name, separator, selection_value) = named_option.partition("=")

        selection_is_valid = (
            bool(separator and selection_name and selection_value) and
            (
                selection_name not in named_values
            )
        )

        if not selection_is_valid:
            raise ValueError(f"Cannot select {argument_kind}: expected unique NAME=VALUE entries")

        named_values[selection_name] = selection_value

    return named_values


def read_image_facts(*, image_profile: str, image_id: str, image_facts_path: Path) -> None:
    """Admit the exact inspected image ID and Peak role contract."""

    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError(f"Cannot benchmark: {image_profile} selection is not a complete immutable image ID")

    inspected_image = json.loads(image_facts_path.read_text())

    image_matches_selection = (
        (inspected_image.get("id") == image_id) and
        (inspected_image.get("os") == "linux") and
        (inspected_image.get("architecture") == "amd64")
    )

    if not image_matches_selection:
        raise ValueError(f"Cannot benchmark: inspected {image_profile} differs from its selected output or platform")

    image_labels = inspected_image.get("labels") or {}
    (expected_role, expected_target) = IMAGE_FACTS[image_profile]

    if image_profile == "benchmark":
        role_identity_matches = (image_labels.get("io.numpde.nmrpeak.role") == expected_role)
    else:
        role_identity_matches = (
            (image_labels.get("io.numpde.nmrpeak.runner.ref") == expected_role) and
            (
                image_labels.get("io.numpde.nmrpeak.runner.target") == expected_target
            )
        )

    if not role_identity_matches:
        raise ValueError(f"Cannot benchmark: inspected {image_profile} lacks its declared Peak role identity")


def checkpoint_facts(repository_root: Path, model_lane: str) -> dict[str, object]:
    """Bind the runner to its declared release digest and named volume."""

    release_path = repository_root / (
        f"models/nmrpeak_{model_lane}_v1/releases/nmrpeak-zenodo-19122815-{model_lane}.json"
    )

    release_declaration = json.loads(release_path.read_text())
    checkpoint_sha256 = release_declaration["checkpoint"]["sha256"]

    if not IMAGE_ID.fullmatch(checkpoint_sha256):
        raise ValueError(f"Cannot benchmark {model_lane}: release checkpoint identity is malformed")

    return {
        "volume": f"nmrpeak-{model_lane}-checkpoint-{checkpoint_sha256.removeprefix('sha256:')}",
        "sha256": checkpoint_sha256,
        "bytes": release_declaration["checkpoint"]["byte_length"],
        "source_closure_sha256": release_declaration["source_closure_sha256"],
        "decode_policy_id": release_declaration["decode_policy_id"],
    }


def select_cases(corpus_bytes: bytes, requested_cases: list[str]) -> list[str]:
    """Admit only cases named by the exact captured benchmark corpus."""

    available_cases = [corpus_case["id"] for corpus_case in json.loads(corpus_bytes)["cases"]]
    selected_cases = requested_cases or available_cases

    cases_are_valid = bool(selected_cases) and (len(set(selected_cases)) == len(selected_cases))
    cases_are_in_corpus = not (set(selected_cases) - set(available_cases))

    if not (cases_are_valid and cases_are_in_corpus):
        raise ValueError("Cannot benchmark: selected cases must be unique members of the captured corpus")

    return selected_cases


def select_images(*, image_arguments: list[str], fact_arguments: list[str]) -> tuple[dict[str, str], dict[str, Path]]:
    """Admit exactly the three shared build outputs used by this comparison."""

    selected_image_ids = parse_named_arguments(named_options=image_arguments, argument_kind="built images")
    inspected_image_paths = parse_named_arguments(named_options=fact_arguments, argument_kind="inspected images")

    image_profiles_match = (
        (set(selected_image_ids) == IMAGE_PROFILES) and
        (
            set(inspected_image_paths) == IMAGE_PROFILES
        )
    )

    if not image_profiles_match:
        raise ValueError("Cannot benchmark: select and inspect the HF runner, CHF runner and benchmark image")

    image_facts_paths = {
        image_profile: Path(image_facts_path)
        for (image_profile, image_facts_path) in inspected_image_paths.items()
    }

    for image_profile in sorted(IMAGE_PROFILES):
        read_image_facts(
            image_profile=image_profile,
            image_id=selected_image_ids[image_profile],
            image_facts_path=image_facts_paths[image_profile],
        )

    return (selected_image_ids, image_facts_paths)


def select_gpus(device_selectors: list[str]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Resolve CPU-only, all-GPU or explicit UUID selection against host inventory."""

    host_gpu_inventory = devices() if device_selectors != ["cpu"] else []

    selected_gpu_devices = [
        gpu_record
        for gpu_record in host_gpu_inventory
        if (device_selectors == ["all"]) or (gpu_record["uuid"] in device_selectors)
    ]

    unavailable_gpu_selectors = (
        set(device_selectors) - {"cpu", "all"} - {
            gpu_record["uuid"]
            for gpu_record in host_gpu_inventory
        }
    )

    gpu_selection_has_all_devices = (device_selectors != ["all"]) or bool(selected_gpu_devices)

    if not ((not unavailable_gpu_selectors) and gpu_selection_has_all_devices):
        missing_gpu_selectors = sorted(unavailable_gpu_selectors) or ["all (no GPUs found)"]

        raise ValueError(f"Cannot select benchmark GPUs: unavailable selectors {missing_gpu_selectors}")

    all_is_the_only_selector = (device_selectors == ["all"])

    device_selection_uses_supported_all_value = ("all" not in device_selectors) or all_is_the_only_selector

    if not device_selection_uses_supported_all_value:
        raise ValueError("Cannot combine all benchmark GPUs with CPU or individual UUID selections")

    device_selectors_are_unique = (len(set(device_selectors)) == len(device_selectors))

    if not device_selectors_are_unique:
        raise ValueError("Cannot select benchmark devices more than once")

    selected_gpu_uuids_are_valid = all(GPU_UUID.fullmatch(gpu_record["uuid"]) for gpu_record in selected_gpu_devices)

    if not selected_gpu_uuids_are_valid:
        raise ValueError("Cannot benchmark: host GPU inventory contains an invalid UUID")

    return (host_gpu_inventory, selected_gpu_devices)


def build_run_records(
    *,
    selected_lanes: list[str],
    selected_gpu_devices: list[dict[str, str]],
    selected_image_ids: dict[str, str],
    checkpoint_by_lane: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    """Bind each model/device case to its selected immutable image and release."""

    requested_device_selectors = [
        "baseline-cpu",
        "cpu",
        *[
            gpu_record["uuid"]
            for gpu_record in selected_gpu_devices
        ],
    ]

    benchmark_runs = []

    for device_selector in requested_device_selectors:
        for model_lane in selected_lanes:
            image_profile = (
                ("hf-runner" if model_lane == "hf" else "chf-runner")
                if device_selector == "baseline-cpu"
                else "benchmark"
            )

            benchmark_runs.append(
                {
                    "id": f"{model_lane}-{device_selector}",
                    "lane": model_lane,
                    "device": device_selector,
                    "image_id": selected_image_ids[image_profile],
                    "image_profile": image_profile,
                    "checkpoint_sha256": checkpoint_by_lane[model_lane]["sha256"],
                    "checkpoint_volume": checkpoint_by_lane[model_lane]["volume"],
                }
            )

    return benchmark_runs


def initialize(benchmark_options: argparse.Namespace) -> None:
    """Freeze one selected image/device/corpus matrix in the owned operation."""

    if not REVISION.fullmatch(benchmark_options.revision):
        raise ValueError("Cannot benchmark: operation source revision is not a full Git commit ID")

    run_directory = benchmark_options.run.resolve(strict=True)
    corpus_source = run_directory / "inputs/repository/benchmark_tools/cases.json"

    captured_corpus_is_regular = corpus_source.is_file() and not corpus_source.is_symlink()

    if not captured_corpus_is_regular:
        raise ValueError("Cannot benchmark: shared capture did not retain the selected corpus")

    corpus_bytes = corpus_source.read_bytes()
    selected_cases = select_cases(corpus_bytes, benchmark_options.case)

    lanes_are_unique = (len(set(benchmark_options.lane)) == len(benchmark_options.lane))
    lanes_are_supported = not (set(benchmark_options.lane) - {"hf", "chf"})

    if not (benchmark_options.lane and lanes_are_unique and lanes_are_supported):
        raise ValueError("Cannot benchmark: select HF and/or CHF exactly once")

    (selected_image_ids, _image_facts_paths) = select_images(
        image_arguments=benchmark_options.image,
        fact_arguments=benchmark_options.image_facts,
    )

    (host_gpu_inventory, selected_gpu_devices) = select_gpus(benchmark_options.device)

    checkpoint_by_lane = {
        model_lane: checkpoint_facts(benchmark_options.root, model_lane)
        for model_lane in benchmark_options.lane
    }

    benchmark_runs = build_run_records(
        selected_lanes=benchmark_options.lane,
        selected_gpu_devices=selected_gpu_devices,
        selected_image_ids=selected_image_ids,
        checkpoint_by_lane=checkpoint_by_lane,
    )

    selected_gpu_lines = "".join(f"{gpu_record['uuid']}\n" for gpu_record in selected_gpu_devices)

    (run_directory / "inputs/selected-devices").write_text(selected_gpu_lines)

    benchmark_directory = run_directory / "benchmark"

    benchmark_directory.mkdir(mode=0o700)
    (benchmark_directory / "logs").mkdir(mode=0o700)

    benchmark_manifest = {
        "source_revision": benchmark_options.revision,
        "status": "running",
        "runs": benchmark_runs,
        "gpus": host_gpu_inventory,
        "repetitions": benchmark_options.repetitions,
        "warmups": benchmark_options.warmups,
        "threads": benchmark_options.threads,
        "cpu_limit": 8,
        "memory_limit_bytes": 32 * 1024**3,
        "cases": selected_cases,
        "corpus_sha256": "sha256:" + sha256(corpus_bytes).hexdigest(),
        "images": {
            image_profile: {"image_id": selected_image_ids[image_profile]}
            for image_profile in sorted(IMAGE_PROFILES)
        },
        "checkpoints": checkpoint_by_lane,
        "system": system_metadata(benchmark_options.docker_server_version),
    }

    (benchmark_directory / "manifest.json").write_text(json.dumps(benchmark_manifest, indent=2) + "\n")
    (benchmark_directory / "cases.json").write_bytes(corpus_bytes)
    (benchmark_directory / "devices.json").write_text(json.dumps(host_gpu_inventory, indent=2) + "\n")

    for (model_lane, checkpoint_record) in checkpoint_by_lane.items():
        (run_directory / f"inputs/{model_lane}.checkpoint-volume").write_text(checkpoint_record["volume"] + "\n")
        (run_directory / f"inputs/{model_lane}.checkpoint-sha256").write_text(checkpoint_record["sha256"] + "\n")


def record_before(benchmark_options: argparse.Namespace) -> None:
    """Record host activity immediately before one immutable worker starts."""

    benchmark_manifest = read_manifest(benchmark_options.run)
    selected_run = find_run(benchmark_manifest, benchmark_options.run_id)
    selected_run["activity_before"] = activity(benchmark_manifest["gpus"])

    write_manifest(benchmark_options.run, benchmark_manifest)


def record_worker(benchmark_options: argparse.Namespace) -> None:
    """Attach operation-owned worker logs and exit state to the scientific report."""

    benchmark_manifest = read_manifest(benchmark_options.run)
    selected_run = find_run(benchmark_manifest, benchmark_options.run_id)
    worker_log_directory = benchmark_options.worker_logs.resolve(strict=True)

    for output_channel in ("stdout", "stderr"):
        worker_output_path = worker_log_directory / f"{output_channel}.log"

        worker_output_is_regular = worker_output_path.is_file() and not worker_output_path.is_symlink()

        if not worker_output_is_regular:
            raise ValueError(f"Cannot retain {benchmark_options.run_id}: operation owner did not publish regular {output_channel} output")

        report_log_filename = (
            f"{benchmark_options.run_id}.jsonl"
            if output_channel == "stdout"
            else f"{benchmark_options.run_id}.stderr.log"
        )

        shutil.copyfile(worker_output_path, benchmark_options.run / "benchmark/logs" / report_log_filename)

    selected_run["exit_code"] = benchmark_options.exit_code
    selected_run["activity_after"] = activity(benchmark_manifest["gpus"])

    if benchmark_options.exit_code != 0:
        selected_run["error"] = (
            f"The operation-owned benchmark worker exited with status {benchmark_options.exit_code}."
        )

    write_manifest(benchmark_options.run, benchmark_manifest)


def finish(benchmark_options: argparse.Namespace) -> None:
    """Write the same measurements and candidate-comparison report as the prior lane."""

    benchmark_manifest = read_manifest(benchmark_options.run)

    benchmark_manifest["status"] = (
        "complete" if all(
            (run_record.get("exit_code") == 0)
            for run_record in benchmark_manifest["runs"]
        ) else "failed"
    )

    benchmark_summary = write_report(benchmark_options.run / "benchmark", benchmark_manifest)

    benchmark_report_is_complete = (benchmark_summary["status"] == "complete")

    if not benchmark_report_is_complete:
        raise SystemExit("Benchmark report is incomplete; inspect the retained operation logs and report.")


def read_manifest(run_directory: Path) -> dict[str, object]:
    """Read one manifest from the common operation's retained domain directory."""

    return json.loads((run_directory / "benchmark/manifest.json").read_text())


def find_run(manifest: dict[str, object], run_id: str) -> dict[str, object]:
    """Select one already admitted model/device run by its stable report key."""

    matching_runs = [run_record for run_record in manifest["runs"] if run_record["id"] == run_id]

    run_id_is_unique = (len(matching_runs) == 1)

    if not run_id_is_unique:
        raise ValueError(f"Cannot update benchmark report: {run_id} is not one selected run")

    return matching_runs[0]


def write_manifest(run_directory: Path, manifest: dict[str, object]) -> None:
    """Retain the current benchmark facts inside the operation output."""

    (run_directory / "benchmark/manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def main() -> None:
    """Expose the fixed input, worker-log and report phases."""

    command_line = argparse.ArgumentParser(description=__doc__)
    subcommands = command_line.add_subparsers(dest="phase", required=True)
    initialize_command = subcommands.add_parser("initialize")

    initialize_command.add_argument("--root", type=Path, required=True)
    initialize_command.add_argument("--run", type=Path, required=True)
    initialize_command.add_argument("--revision", required=True)
    initialize_command.add_argument("--docker-server-version", required=True)
    initialize_command.add_argument("--image", action="append", default=[])
    initialize_command.add_argument("--image-facts", action="append", default=[])
    initialize_command.add_argument("--device", action="append")
    initialize_command.add_argument("--lane", action="append", choices=("hf", "chf"), default=[])
    initialize_command.add_argument("--case", action="append", default=[])
    initialize_command.add_argument("--threads", type=int, default=MAX_CPU_THREADS)
    initialize_command.add_argument("--warmups", type=int, default=3)
    initialize_command.add_argument("--repetitions", type=int, default=20)
    before_command = subcommands.add_parser("before")

    before_command.add_argument("--run", type=Path, required=True)
    before_command.add_argument("--run-id", required=True)
    record_worker_command = subcommands.add_parser("record-worker")

    record_worker_command.add_argument("--run", type=Path, required=True)
    record_worker_command.add_argument("--run-id", required=True)
    record_worker_command.add_argument("--worker-logs", type=Path, required=True)
    record_worker_command.add_argument("--exit-code", type=int, required=True)
    finish_command = subcommands.add_parser("finish")

    finish_command.add_argument("--run", type=Path, required=True)
    benchmark_options = command_line.parse_args()

    if benchmark_options.phase == "initialize":
        benchmark_options.device = benchmark_options.device or ["all"]
        benchmark_options.lane = benchmark_options.lane or ["hf", "chf"]

        if (
            (benchmark_options.repetitions < 1) or
            (benchmark_options.warmups < 0) or
            (not (1 <= benchmark_options.threads <= MAX_CPU_THREADS))
        ):
            command_line.error("threads must be 1..8, repetitions positive and warmups nonnegative")

        initialize(benchmark_options)
    elif benchmark_options.phase == "before":
        record_before(benchmark_options)
    elif benchmark_options.phase == "record-worker":
        record_worker(benchmark_options)
    else:
        finish(benchmark_options)


if __name__ == "__main__":
    main()
