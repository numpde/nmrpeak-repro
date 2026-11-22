"""Keep installed-service fixture containment tied to exact owned resources."""

import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('scientific_service_lane', Path(__file__).parents[2] / 'scripts/scientific-service-test.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class LocalServiceLaneTests(unittest.TestCase):
    def test_distinct_clock_namespaces_with_common_boot_and_monotonic_offset_are_comparable(self):
        first = {'time_namespace': 'time:[1]', 'boot_id': 'same', 'offsets': 'monotonic 0 0\nboottime 0 0\n'}
        second = {'time_namespace': 'time:[2]', 'boot_id': 'same', 'offsets': 'monotonic 0 0\nboottime 10 0\n'}
        module.LocalServiceQualification.require_comparable_clocks(first, second)
        for changed in (second | {'boot_id': 'other'}, second | {'offsets': 'monotonic 1 0\n'}):
            with self.assertRaises(AssertionError):
                module.LocalServiceQualification.require_comparable_clocks(first, changed)

    def owner(self):
        owner = object.__new__(module.LocalServiceQualification)
        owner.owner = 'fixture-owner'
        owner.docker = ['docker', '--host', 'unix:///selected-engine.sock']
        owner.write = Mock()
        owner.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner._containing = owner._stop_requested = False
        owner.startup_fault = None
        owner.delivery_family = None
        owner.active_fault = None
        owner.idle_fault = None
        return owner

    def test_observation_cannot_accept_a_late_success(self):
        owner = self.owner()
        predicate = Mock(return_value=True)
        with patch.object(module.time, 'monotonic', side_effect=[10, 10, 12]):
            with self.assertRaises(TimeoutError):
                owner.wait(predicate, 1)
        predicate.assert_called_once_with()

    def test_expired_observation_does_not_start_another_exchange(self):
        owner = self.owner()
        predicate = Mock()
        with patch.object(module.time, 'monotonic', return_value=10):
            with self.assertRaises(TimeoutError):
                owner.wait(predicate, 0)
        predicate.assert_not_called()

    def test_campaign_remainder_caps_commands_without_limiting_original_containment(self):
        owner = self.owner()
        owner._campaign_not_after = 12
        with patch.object(module.time, 'monotonic', return_value=10):
            self.assertEqual(owner.observation_seconds(90), 2)
        with patch.object(module.time, 'monotonic', return_value=13):
            with self.assertRaises(TimeoutError):
                owner.observation_seconds(90)
            owner._containing = True
            self.assertEqual(owner.observation_seconds(90), 90)

    def test_containment_still_observes_its_own_wait_deadline(self):
        owner = self.owner()
        owner._containing = True
        with patch.object(module.time, 'monotonic', side_effect=[10, 10, 12]):
            with self.assertRaises(TimeoutError):
                owner.wait(lambda: True, 1)

    def test_overhead_baseline_rejects_a_different_resource_profile_before_reading_inputs(self):
        owner = self.owner()
        baseline = {'services': {role: {'cpus': 4} for role in ('provider', 'hf-runner', 'chf-runner')}}
        current = {'services': {role: {'cpus': 4} for role in ('provider', 'hf-runner', 'chf-runner')}}
        current['services']['hf-runner']['cpus'] = 8
        owner.peer_file = Mock()
        with tempfile.TemporaryDirectory() as directory:
            owner.baseline_directory = Path(directory)
            (owner.baseline_directory / 'compose.json').write_text(module.json.dumps(baseline))
            with self.assertRaises(AssertionError):
                owner.verify_baseline_profile(current, {})
        owner.peer_file.assert_not_called()

    def test_container_inventory_requests_full_ids_before_binding_cleanup(self):
        owner = self.owner()
        identity = 'a' * 64
        owner.run_command = Mock(return_value=SimpleNamespace(stdout=identity + '\n'))
        record = {'Id': identity, 'Config': {'Labels': {
            module.OWNER_LABEL: owner.owner, 'com.docker.compose.project': owner.owner,
            'com.docker.compose.service': 'provider'}}}
        owner.engine_json = Mock(return_value=[record])
        self.assertEqual(owner.containers(), {'provider': record})
        self.assertIn('--no-trunc', owner.run_command.call_args.args[0])
        owner.engine_json.assert_called_once_with('container', 'inspect', identity)

    def test_failed_stop_and_failed_inventory_keep_both_original_causes_without_removal(self):
        owner = self.owner()
        stop, inventory = OSError('original stop failed'), OSError('cannot confirm current inventory')
        owner.containers = Mock(side_effect=[{'provider': {'Id': 'a' * 64}}, inventory])
        owner.run_command = Mock(side_effect=stop)
        with self.assertRaises(BaseExceptionGroup) as caught:
            owner.stop_and_remove()
        self.assertEqual(caught.exception.exceptions, (stop, inventory))
        owner.run_command.assert_called_once_with([
            *owner.docker, 'stop', '--timeout', '60', 'a' * 64,
        ])

    def test_timed_out_probe_is_stopped_and_removed_using_its_original_identity(self):
        owner = self.owner()
        owner.probe_number = 0
        identity = 'b' * 64
        timeout = TimeoutError('original attached probe observation expired')
        owner.run_command = Mock(side_effect=[SimpleNamespace(stdout=identity), timeout,
                                             SimpleNamespace(stdout=''), SimpleNamespace(stdout='')])
        owner.engine_json = Mock(return_value=[{'Id': identity, 'State': {'Running': True}, 'Config': {'Labels': {
            module.OWNER_LABEL: owner.owner, 'com.docker.compose.project': owner.owner,
            'com.docker.compose.service': 'probe-1'}}}])
        with self.assertRaises(TimeoutError) as caught:
            owner.probe('sha256:' + 'c' * 64, ['-I', '-c', 'pass'])
        self.assertIs(caught.exception, timeout)
        calls = [call.args[0] for call in owner.run_command.call_args_list]
        self.assertIn('create', calls[0])
        self.assertIn('--label', calls[0])
        self.assertEqual(calls[1], [*owner.docker, 'start', '--attach', identity])
        self.assertEqual(calls[2], [*owner.docker, 'stop', '--timeout', '5', identity])
        self.assertEqual(calls[3], [*owner.docker, 'rm', identity])

    def test_failed_scientific_shutdown_exports_fixture_evidence_and_preserves_resources(self):
        owner = self.owner()
        records = {name: {'Id': identity, 'State': {'Running': False}}
                   for name, identity in (('provider', 'a' * 64), ('fixture', 'b' * 64))}
        owner.containers = Mock(return_value=records)
        owner.engine_json = Mock(return_value=[{'State': {'ExitCode': 1}}])
        owner.run_command = Mock(return_value=SimpleNamespace(stdout='', stderr=''))
        with tempfile.TemporaryDirectory() as directory:
            owner.output = Path(directory)
            with self.assertRaises(BaseExceptionGroup):
                owner.stop_and_remove()
            calls = [call.args[0] for call in owner.run_command.call_args_list]
            self.assertIn([*owner.docker, 'cp', 'b' * 64 + ':/fixture-state/.',
                           str(owner.output / 'fixture-artifacts')], calls)
        self.assertFalse(any('rm' in call for call in calls))
