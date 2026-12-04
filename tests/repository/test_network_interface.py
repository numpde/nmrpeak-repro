"""Exercise explicit and interactive acquisition-route selection."""

import os
import pty
import select
import subprocess
import time
import unittest
from pathlib import Path


class NetworkInterfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repository_root = Path(__file__).resolve().parents[2]

        self.selection_arguments = [
            "bash",
            "-eu",
            "-c",
            'source "$1"; select_network_interface; printf "selected=%s\\n" "$NETWORK_INTERFACE_SELECTED"',
            "bash",
            str(self.repository_root / "scripts/network-interface.sh"),
        ]

    def test_explicit_system_and_invalid_selections(self) -> None:
        for (value, succeeds) in (("system", True), ("", False), ("../bad", False)):
            with self.subTest(value=value):
                env = {
                    **os.environ,
                    "NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN": "command line",
                    "NMRPEAK_NETWORK_INTERFACE_INPUT": value,
                }

                result = subprocess.run(self.selection_arguments, env=env, capture_output=True, text=True)

                self.assertEqual(result.returncode == 0, succeeds, result.stderr)

                if succeeds:
                    self.assertIn("selected=system", result.stdout)

    def test_headless_omission_and_ambient_selector_refuse(self) -> None:
        for origin in ("undefined", "environment"):
            with self.subTest(origin=origin):
                env = {
                    **os.environ,
                    "NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN": origin,
                    "NMRPEAK_NETWORK_INTERFACE_INPUT": "system",
                }

                result = subprocess.run(
                    self.selection_arguments,
                    env=env,
                    capture_output=True,
                    text=True,
                    start_new_session=True
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("selected=", result.stdout)

    def test_resolved_parent_selection_is_reused_without_relabeling_it(self) -> None:
        """A child receives the parent's selection instead of asking again."""

        for selected_route in ("lo", "system"):
            with self.subTest(route=selected_route):
                chooser_process = subprocess.run(
                    self.selection_arguments,
                    env=os.environ
                    | {
                        "NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN": "resolved",
                        "NMRPEAK_NETWORK_INTERFACE_INPUT": selected_route,
                    },
                    capture_output=True,
                    text=True,
                    start_new_session=True,
                    timeout=3,
                    check=False,
                )

                self.assertEqual(0, chooser_process.returncode, msg=chooser_process.stderr)
                self.assertEqual("selected=" + selected_route + "\n", chooser_process.stdout)

    def test_missing_resolved_parent_selection_refuses_without_prompting(self) -> None:
        """A broken parent handoff cannot become a new route-selection request."""

        chooser_process = subprocess.run(
            self.selection_arguments,
            env=os.environ
            | {
                "NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN": "resolved",
                "NMRPEAK_NETWORK_INTERFACE_INPUT": "",
            },
            capture_output=True,
            text=True,
            start_new_session=True,
            timeout=3,
            check=False,
        )

        self.assertEqual(2, chooser_process.returncode)
        self.assertNotIn("selected=", chooser_process.stdout)
        self.assertIn("the parent did not supply", chooser_process.stderr)

    def test_interactive_choice_has_no_default(self) -> None:
        (pid, master) = pty.fork()

        if pid == 0:
            env = {**os.environ, "NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN": "undefined"}

            os.execvpe("bash", self.selection_arguments, env)

        output = b""

        try:
            deadline = time.monotonic() + 10

            while (b"Select NETWORK_INTERFACE (Enter cancels)" not in output) and (time.monotonic() < deadline):
                if select.select([master], [], [], 1)[0]:
                    output += os.read(master, 4096)

            self.assertIn(b"Enter cancels", output)
            os.write(master, b"1\n")

            while (b"selected=system" not in output) and (time.monotonic() < deadline):
                if select.select([master], [], [], 1)[0]:
                    try:
                        output += os.read(master, 4096)
                    except OSError:
                        break

            self.assertIn(b"selected=system", output)
            (_, status) = os.waitpid(pid, 0)

            self.assertEqual(0, os.waitstatus_to_exitcode(status))
            pid = 0
        finally:
            os.close(master)

            if pid:
                os.kill(pid, 9)
                os.waitpid(pid, 0)


if __name__ == "__main__":
    unittest.main()
