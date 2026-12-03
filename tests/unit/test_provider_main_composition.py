"""Pin the production JobService composition to Peak's deployed policy."""

from provider_core.diagnostic_reporting import ReportingSettings
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.job_service import JobServicePolicy
from nmrpeak_provider import provider_main
from tests.fakes.interpreter_settings import configured_interpreter
from nmrpeak_provider.input_interpreter import InputInterpreter
from nmrpeak_provider.interpreter_policy import InterpreterPolicy
from tests.unit.test_shared_interpreter_adapter import Factory
from nmrpeak_provider.provider_config import ProcessPolicy


class ProviderMainCompositionTests(unittest.TestCase):
    def test_startup_uses_shared_proxy_for_api_and_interpreter(self):
        from provider_core.shared_grants import SharedGrants
        from nmrpeak_provider import provider_startup

        grants = SharedGrants('nmr-api-delivery', 1000)
        policy = SimpleNamespace(api=object(), shared=grants, interpreter=object())

        with (
            patch.object(provider_startup, 'read_startup_file', return_value=b'configuration'),
            patch.object(provider_startup, 'decode_provider_config', return_value=policy),
            patch.object(provider_startup.ProviderClients, 'from_config') as clients,
            patch.object(provider_startup.InputInterpreter, 'from_directory') as interpreter,
        ):
            provider_startup.load_provider_startup()

        clients.assert_called_once_with(policy.api, grants=grants)

        interpreter.assert_called_once_with(
            provider_startup.INTERPRETER_CONFIG_DIRECTORY,
            policy.interpreter,
            proxy_socket=str(grants.proxy_socket),
        )

    def test_deployment_process_table_remains_the_single_policy_source(self):
        root = Path(__file__).resolve().parents[2]

        from nmrpeak_provider.provider_config import decode_provider_config

        selected = decode_provider_config((root / "deployments/localhost/provider.toml").read_bytes())

        self.assertEqual(
            ProcessPolicy(
                feed_seconds=5,
                hello_seconds=3600,
                observation_seconds=1,
                recovery_seconds=90,
                retry_max_seconds=30,
                settle_seconds=10,
            ),
            selected.process,
        )

    def test_job_service_keeps_serial_attempts_and_exact_recovery_policy(self):
        process = ProcessPolicy(
            feed_seconds=5,
            hello_seconds=3600,
            observation_seconds=1,
            recovery_seconds=90,
            retry_max_seconds=30,
            settle_seconds=10,
        )

        startup = SimpleNamespace(
            policy=SimpleNamespace(process=process),
            clients=SimpleNamespace(
                provider_ref="provider:nmrpeak-fixture",
                new_api=lambda: None,
                new_delivery=lambda: None
            ),
            interpreter=SimpleNamespace(diagnostic_secrets=("fixture-key",)),
        )

        stopping = object()
        offerings = (object(),)
        reporting = ReportingSettings()

        with patch("nmrpeak_provider.provider_main.JobService") as service_factory:
            provider_main._new_job_service(startup, offerings, stopping, reporting=reporting)

        arguments = service_factory.call_args.kwargs

        self.assertIs(reporting, arguments["reporting"])

        self.assertEqual(
            JobServicePolicy(
                feed_seconds=5,
                hello_seconds=3600,
                observation_seconds=1,
                drain_retry_seconds=30,
                settle_seconds=10
            ),
            arguments["policy"],
        )

        self.assertEqual(1, arguments["limits"].maximum_attempts)
        self.assertEqual(65536, arguments["limits"].maximum_input_bytes)
        self.assertEqual(262144, arguments["limits"].maximum_control_bytes)
        self.assertEqual(262144, arguments["limits"].maximum_pending_terminal_bytes)
        self.assertIs(arguments["stopping"], stopping)
        self.assertIs(arguments["execution_stopping"], stopping)
        self.assertEqual(frozenset({"open"}), arguments["allowed_job_states"])
        self.assertEqual(5, arguments["delivery_retry_initial_seconds"])
        self.assertEqual(30, arguments["delivery_retry_max_seconds"])
        self.assertIs(type(arguments["observation_recovery"]), ObservationRecovery)

        self.assertEqual(
            (90, 30),
            (arguments["observation_recovery"].gap_seconds, arguments["observation_recovery"].backoff_max_seconds),
        )

        self.assertIs(type(arguments["condition_recovery"]), ConditionRecovery)

        self.assertEqual(
            (90, 30),
            (arguments["condition_recovery"].window_seconds, arguments["condition_recovery"].backoff_max_seconds),
        )

        self.assertEqual(1, arguments["maximum_preparations"])
        self.assertIsNone(arguments["pre_start_delay_seconds"])
        self.assertIsNone(arguments["on_hello_accepted"])
        api = SimpleNamespace(can_refresh_hello=Mock(return_value=True))
        failure = RuntimeError("fixture retired Hello timeout")

        self.assertEqual(30, arguments["new_hello_retry_policy"](api)(failure))
        api.can_refresh_hello.assert_called_once_with(failure)
        self.assertEqual(("fixture-key",), arguments["diagnostic_secrets"])

    def test_hello_retry_policy_raises_the_original_failure(self):
        failure = RuntimeError("fixture Hello failure")
        api = SimpleNamespace(can_refresh_hello=Mock(return_value=False))
        retry = provider_main._new_hello_retry_policy(api, retry_seconds=30)

        with self.assertRaises(RuntimeError) as caught:
            retry(failure)

        self.assertIs(caught.exception, failure)
        api.can_refresh_hello.assert_called_once_with(failure)


class ProviderMainReadinessCompositionTests(unittest.TestCase):
    def test_process_policy_delegates_application_namespaces_to_shared_logging(self):
        from nmrpeak_provider import process_logging

        reporting = process_logging.reporting_settings()

        self.assertEqual("WARNING", reporting.logging_level_name)
        self.assertEqual((("nmrpeak_provider", "INFO"), ("nmrpeak_runner", "INFO")), reporting.logging_namespaces)

        with patch("nmrpeak_provider.process_logging.configure_logging") as configure:
            process_logging.configure_process_logging(reporting)

        configure.assert_called_once_with("WARNING", namespaces=reporting.logging_namespaces)

    def test_each_lane_binds_the_captured_interpreter_classifier(self):
        factory = Factory("model", None)

        interpreter = configured_interpreter(
            (factory,),
            (SimpleNamespace(configuration_id="model", api_key="fixture-key"),),
            InterpreterPolicy(interpretation_timeout_seconds=30),
        )

        startup = SimpleNamespace(
            policy=SimpleNamespace(generations={"hf": "hf-generation", "chf": "chf-generation"}),
            clients=SimpleNamespace(
                settings=SimpleNamespace(identity=SimpleNamespace(origin="https://api.example")),
                provider_ref="provider:nmrpeak-fixture",
            ),
            interpreter=interpreter,
        )

        lanes = (provider_main.HF_LIFECYCLE_LANE, provider_main.CHF_LIFECYCLE_LANE)

        offerings = tuple(
            provider_main._new_job_offering(
                lane,
                SimpleNamespace(host=object()),
                startup,
                report_failure=lambda *_args, **_kwargs: None,
            )
            for lane in lanes
        )

        self.assertEqual(
            ["mol_from_1h_peaks", "mol_from_1h_13c_formula"],
            [
                offering.announcement.analysis_kind_ref
                for offering in offerings
            ],
        )

        for offering in offerings:
            callback = offering.input_pre_start_delay_seconds

            self.assertIs(callback.__self__, interpreter)
            self.assertIs(callback.__func__, InputInterpreter.prose_retry_seconds)

        self.assertEqual([], factory.requests)

        first_reporting = ReportingSettings(logging_level_name="INFO")
        next_reporting = ReportingSettings(logging_level_name="WARNING")

        with patch(
            "nmrpeak_provider.provider_main.reporting_settings",
            side_effect=[first_reporting, next_reporting]
        ) as snapshots:
            with patch("nmrpeak_provider.provider_main.NmrpeakAnalysisSession") as sessions:
                offerings[0].new_session()
                offerings[0].new_session()

        self.assertEqual(2, snapshots.call_count)
        self.assertIs(first_reporting, sessions.call_args_list[0].kwargs["reporting"])
        self.assertIs(next_reporting, sessions.call_args_list[1].kwargs["reporting"])
        self.assertEqual(interpreter.diagnostic_secrets, sessions.call_args_list[0].kwargs["diagnostic_secrets"])
        self.assertIs(first_reporting, sessions.call_args_list[0].kwargs["report_failure"].keywords["reporting"])
