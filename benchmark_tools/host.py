"""Read the host GPU inventory for an explicitly selected benchmark run."""

import argparse
import csv
import json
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

    if len({gpu_device["uuid"] for gpu_device in gpu_devices}) != len(gpu_devices):
        raise ValueError("Cannot inventory GPUs: duplicate GPU UUIDs")

    return gpu_devices


def main() -> None:
    """Expose only the read-only host device inventory command."""
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("action", choices=("devices",))
    parser.parse_args()
    sys.stdout.write(json.dumps(devices(), indent=2) + "\n")


if __name__ == "__main__":
    main()
