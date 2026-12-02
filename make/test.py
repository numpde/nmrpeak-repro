"""Capture offline test grants; the shell's SDK scope owns all containers."""

import argparse
import json
import os
from pathlib import Path
import subprocess

from repository_checks.test_snapshot import materialize


def capture(repository, run, image, endpoint):
    snapshot = run / "inputs/repository"
    identity = materialize(repository, snapshot)

    environment = {
        name: value
        for (name, value) in os.environ.items()
        if not name.startswith(("DOCKER_", "COMPOSE_", "BUILDX_"))
    }

    environment.update(
        NMRPEAK_TEST_IMAGE=image,
        NMRPEAK_TEST_UID=str(os.getuid()),
        NMRPEAK_TEST_GID=str(os.getgid()),
        NMRPEAK_TEST_CHECKOUT=str(snapshot),
    )

    rendered = subprocess.run(
        [
            "docker",
            "--host",
            endpoint,
            "compose",
            "--env-file",
            "/dev/null",
            "--project-directory",
            str(snapshot),
            "-f",
            str(snapshot / "compose/test.yml"),
            "config",
            "--format",
            "json",
        ],
        env=environment,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )

    service = json.loads(rendered.stdout)["services"]["test-runner"]

    (run / "inputs/service.json").write_text(json.dumps(service))
    (run / "tests.json").write_text(json.dumps({"snapshot": identity, "image": image}))
    print(f"Test source snapshot: {identity}")


def case(run, destination, entrypoint, arguments):
    service = json.loads((run / "inputs/service.json").read_text())
    service["command"] = arguments

    if entrypoint:
        service["entrypoint"] = [entrypoint]

    # The shared topology supplies a smaller noexec /tmp. Replace that list
    # with this lane's captured grant rather than merging duplicate mounts.
    with destination.open("w") as output:
        output.write("services:\n"
            "  worker-offline:\n")

        for (name, value) in service.items():
            merge = "!override " if name == "tmpfs" else ""

            output.write(f"    {json.dumps(name)}: {merge}{json.dumps(value)}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    capture_arguments = actions.add_parser("capture")

    capture_arguments.add_argument("repository", type=Path)
    capture_arguments.add_argument("run", type=Path)
    capture_arguments.add_argument("image")
    capture_arguments.add_argument("endpoint")
    case_arguments = actions.add_parser("case")

    case_arguments.add_argument("run", type=Path)
    case_arguments.add_argument("destination", type=Path)
    case_arguments.add_argument("entrypoint")
    case_arguments.add_argument("arguments", nargs=argparse.REMAINDER)
    selected = parser.parse_args()

    if selected.action == "capture":
        capture(selected.repository, selected.run, selected.image, selected.endpoint)
    else:
        case(selected.run, selected.destination, selected.entrypoint, selected.arguments)


if __name__ == "__main__":
    main()
