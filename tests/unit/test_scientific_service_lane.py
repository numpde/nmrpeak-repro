"""Keep scientific comparisons and shutdown admission tied to retained evidence."""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.installed import handoff_fault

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
            evidence.verify_baseline_profile(current)

        evidence.peer_file.assert_not_called()

    def test_idle_availability_requires_accepted_inventory_until_deliberate_shutdown(self) -> None:
        evidence = self.evidence()
        evidence._idle_death = {'signal_at': 10}
        snapshots = [
            {'event': 'hello_ack', 'at': 1, 'kinds': ['target', 'healthy']},
            {'event': 'hello_ack', 'at': 11, 'kinds': ['healthy']},
            {'event': 'hello_ack', 'at': 21, 'kinds': []},
        ]

        evidence.require_idle_publication({'idle_events': snapshots}, 20)

        with self.assertRaises(AssertionError):
            evidence.require_idle_publication({'idle_events': snapshots[1:]}, 20)

        snapshots.insert(2, {'event': 'hello_ack', 'at': 15, 'kinds': []})

        with self.assertRaises(AssertionError):
            evidence.require_idle_publication({'idle_events': snapshots}, 20)

    def test_installed_probe_forwards_the_deployment_command_to_the_provider(self) -> None:
        with (
            patch.object(handoff_fault, 'install_probe') as install,
            patch.object(handoff_fault.provider_main, 'main', return_value=7) as provider,
        ):
            status = handoff_fault.main([
                '--root', '/tmp/probe', '--job', 'job:hf-2-small-prose', '--mode', 'capture-kill',
                '--config', '/run/config/nmrpeak-provider/provider.toml',
            ])

        install.assert_called_once_with(Path('/tmp/probe'), 'job:hf-2-small-prose', 'capture-kill')
        provider.assert_called_once_with(['--config', '/run/config/nmrpeak-provider/provider.toml'])
        self.assertEqual(7, status)

    def test_withdrawal_uses_accepted_inventory_time_even_when_checked_later(self) -> None:
        evidence = self.evidence()
        run = evidence.output
        campaign = evidence.campaign | {'kind': 'active', 'family': 'hf'}
        scientific_lane.write_record(run / 'campaign.json', campaign)
        scientific_lane.write_record(run / 'campaign-state.json', {'_fault_not_after': 20})
        healthy = ['healthy']
        peer = {'ready.json': {'analysis_kinds': {'chf': 'healthy'}}}
        timely = {'at': 18, 'kinds': healthy}
        renewed = {'at': 25, 'kinds': healthy}
        scientific_lane.write_record(run / 'observed-peer.json',
                                     peer | {'announcements.json': [timely, renewed]})

        with patch.object(scientific_lane.time, 'monotonic', return_value=100):
            scientific_lane.admission(run, 'withdrawn')

        for announcements in (
            [renewed],
            [{'at': 9, 'kinds': healthy}, renewed],
            [timely, {'at': 25, 'kinds': ['target', 'healthy']}],
        ):
            with self.subTest(announcements=announcements):
                scientific_lane.write_record(run / 'observed-peer.json',
                                             peer | {'announcements.json': announcements})

                with self.assertRaises(AssertionError):
                    scientific_lane.admission(run, 'withdrawn')

    def test_idle_log_retains_final_observations_without_publishing_operator_reports(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / 'provider.log'
        retired = {'event': 'retired', 'settled': True, 'returncode': -9}
        log.write_text('ordinary service output\n'
                       + json.dumps({'nmrpeak_idle_event': retired}) + '\n'
                       + 'ERROR Provider failure: private shutdown details\n')
        observer = Path(__file__).parents[1] / 'installed/scientific_service_observer.py'
        result = subprocess.run([sys.executable, '-B', str(observer), 'idle-log', str(log)],
                                capture_output=True, text=True, check=True)

        self.assertEqual({'idle_events': [retired]}, json.loads(result.stdout))
        self.assertNotIn('private shutdown details', result.stdout)

    def test_idle_history_reads_retained_observations_without_live_container_handles(self) -> None:
        evidence = self.evidence()
        evidence.idle_fault = {'family': 'hf'}
        evidence._idle_death = {'signal_at': 10}
        evidence._idle_ack = {'at': 11}
        jobs = ['job:chf-' + suffix for suffix in
                ('0-small-structured', '1-medium-structured', '2-small-prose')]
        healthy = {'started': jobs, 'reports': {job: {'started_at': 12} for job in jobs}}
        events = [
            {'event': 'hello_ack', 'at': 1, 'kinds': ['mol_from_1h_peaks', 'mol_from_1h_13c_formula']},
            {'event': 'hello_ack', 'at': 11, 'kinds': ['mol_from_1h_13c_formula']},
            *[{'event': 'submission', 'runner_ref': 'nmrpeak_chf_v1', 'job_ref': job, 'generation': True}
              for job in jobs],
        ]
        scientific_lane.write_record(evidence.output / 'observed-handoff.json', {'idle_events': events})
        scientific_lane.write_record(evidence.output / 'observed-peer.json',
                                     {'handoffs': [{'job_ref': job} for job in jobs]})

        evidence.verify_idle_history(healthy)

        self.assertEqual(healthy, scientific_lane.read_record(evidence.output / 'idle-history.json')['healthy'])

    def test_worker_fault_requires_original_identity_before_arming(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'fault'
        observer = Path(__file__).parents[1] / 'installed/worker_fault.py'
        result = subprocess.run([sys.executable, '-B', str(observer), '--root', str(root), '--action', 'kill'],
                                capture_output=True, text=True, check=False)

        self.assertEqual(2, result.returncode)
        self.assertIn('--worker-json', result.stderr)
        self.assertIn('required', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertFalse(root.exists())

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

    def test_unresolved_attempt_shutdown_preserves_failure_status_after_resource_release(self) -> None:
        evidence = self.evidence()
        run = evidence.output
        scientific_lane.write_record(run / 'campaign.json',
                                     evidence.campaign | {'kind': 'active', 'action': 'hold'})
        for role in ('hf-runner', 'chf-runner'):
            scientific_lane.write_record(run / ('observed-stop-' + role + '.json'),
                                         {'workers': [], 'scratch': []})
        scientific_lane.write_record(run / 'stopped.json',
                                     {'provider': {'State': {'ExitCode': 0, 'Running': False}}})

        with self.assertRaises(AssertionError):
            scientific_lane.admission(run, 'stop')

        scientific_lane.write_record(run / 'stopped.json',
                                     {'provider': {'State': {'ExitCode': 1, 'Running': False}}})
        scientific_lane.admission(run, 'stop')

    def test_active_gate_waits_for_start_and_submission_snapshots_after_worker_stops(self) -> None:
        evidence = self.evidence()
        run = evidence.output
        job = 'job:chf-1-medium-structured'
        scientific_lane.write_record(run / 'campaign.json', evidence.campaign | {
            'kind': 'active', 'family': 'chf', 'action': 'hold', 'handoff_job': job,
        })
        scientific_lane.write_record(run / 'observed-active.json', {'process_state': 'T'})
        scientific_lane.write_record(run / 'observed-peer.json', {})
        scientific_lane.write_record(run / 'observed-handoff.json', {})

        with self.assertRaises(SystemExit) as pending:
            scientific_lane.pending(run, 'active')
        self.assertEqual(3, pending.exception.code)

        scientific_lane.write_record(run / 'observed-peer.json',
                                     {'started-attempts.json': {job: 'attempt:original'}})
        with self.assertRaises(SystemExit) as pending:
            scientific_lane.pending(run, 'active')
        self.assertEqual(3, pending.exception.code)

        scientific_lane.write_record(run / 'observed-handoff.json',
                                     {'generation_submissions': [{'job_ref': job}]})
        scientific_lane.pending(run, 'active')
