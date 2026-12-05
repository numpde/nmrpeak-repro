# Copyright (c) 2026 NMRPeak contributors.
"""Read host hardware facts for an explicitly selected benchmark run."""

import argparse
import csv
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

GPU_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
GPU_FIELD_COUNT = 5

GPU_QUERY = (
    "nvidia-smi",
    "--query-gpu=uuid,name,pci.bus_id,memory.total,driver_version",
    "--format=csv,noheader,nounits",
)


def devices() -> list[dict[str, str]]:
    """Return the local GPU identities used by benchmark selection."""

    gpu_query = subprocess.run(
        GPU_QUERY,
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )

    gpu_devices = []

    for device_row in csv.reader(gpu_query.stdout.splitlines(), skipinitialspace=True):
        field_values = [field_value.strip() for field_value in device_row]

        if not ((len(field_values) == GPU_FIELD_COUNT) and (GPU_UUID.fullmatch(field_values[0]) is not None)):
            raise ValueError(f"Cannot inventory GPUs: malformed nvidia-smi row {field_values!r}")

        gpu_devices.append(dict(zip(("uuid", "name", "pci_bus_id", "memory_mib", "driver"), field_values, strict=True)))

    gpu_uuids_are_unique = (len({gpu_device["uuid"] for gpu_device in gpu_devices}) == len(gpu_devices))

    if not gpu_uuids_are_unique:
        raise ValueError("Cannot inventory GPUs: duplicate GPU UUIDs")

    return gpu_devices


def activity(gpu_devices: list[dict[str, str]]) -> dict[str, object]:
    """Record the host load and selected GPU utilization around one worker."""

    activity_snapshot: dict[str, object] = {
        "utc": datetime.now(UTC).isoformat(),
        "load_average": os.getloadavg(),
    }

    if gpu_devices:
        for (activity_section, query_arguments) in (
            ("gpu", "--query-gpu=uuid,utilization.gpu,memory.used,temperature.gpu"),
            ("compute_processes", "--query-compute-apps=gpu_uuid,pid,used_memory"),
        ):
            activity_query = subprocess.run(
                ["nvidia-smi", query_arguments, "--format=csv,noheader,nounits"],
                check=True,
                capture_output=True,
                text=True,
                env={"PATH": "/usr/bin:/bin"},
            )

            activity_snapshot[activity_section] = activity_query.stdout.splitlines()

    return activity_snapshot


def system_metadata(docker_server_version: str) -> dict[str, object]:
    """Record the host and selected Docker server versions without environment data."""

    os_release = platform.freedesktop_os_release()
    memory_fields = dict(memory_line.split(":", 1) for memory_line in Path("/proc/meminfo").read_text().splitlines())

    cpu_inventory = subprocess.run(
        ["lscpu", "--json"],
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )

    return {
        "observed_at_utc": datetime.now(UTC).isoformat(),
        "os": {
            release_field: os_release[release_field]
            for release_field in ("ID", "VERSION_ID", "PRETTY_NAME")
            if release_field in os_release
        },
        "kernel": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "cpu": json.loads(cpu_inventory.stdout),
        "memory_total_bytes": int(memory_fields["MemTotal"].split()[0]) * 1024,
        "swap_total_bytes": int(memory_fields["SwapTotal"].split()[0]) * 1024,
        "docker_server_version": docker_server_version,
    }


def main() -> None:
    """Expose only the read-only host device inventory command."""
    command_line = argparse.ArgumentParser(description=__doc__)

    command_line.add_argument("action", choices=("devices",))
    command_line.parse_args()
    sys.stdout.write(json.dumps(devices(), indent=2) + "\n")


if __name__ == "__main__":
    main()
