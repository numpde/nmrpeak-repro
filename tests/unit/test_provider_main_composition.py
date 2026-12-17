"""Pin the production JobService composition to Peak's deployed policy."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import unittest
from unittest.mock import Mock, patch

from nmr_diagnostics import Sensitivity
from provider_core.configuration import ConfigurationSnapshot
from provider_core.diagnostic_reporting import DiagnosticSettings, ReportingSettings
from provider_core.execution import ConditionRecovery, ObservationRecovery
from provider_core.job_service import JobOffering, JobServicePolicy
from provider_core.attempt_record import RecoveryScope
from nmrpeak_provider import provider_main
from tests.fakes.interpreter_settings import configured_interpreter
from nmrpeak_provider.input_interpreter import InputInterpreter
from tests.fakes.interpreter_settings import interpreter_policy
from tests.unit.test_shared_interpreter_adapter import Factory
from nmrpeak_provider.provider_config import ProcessPolicy, decode_provider_config


class ProviderMainCompositionTests(unittest.TestCase):
    def test_interpretation_refusal_is_handed_off_before_the_next_job_is_processed(self) -> None:
        """A signed TLS service accepts one durable refusal before the next START."""
        self._run_two_job_failure_scenario("model_report")

    def test_endpoint_exhaustion_is_durably_reported_before_the_next_job(self) -> None:
        """Actual model-service refusals settle without consuming the next Job."""
        self._run_two_job_failure_scenario("endpoints_exhausted")

    def test_interpretation_deadline_is_durably_reported_before_the_next_job(self) -> None:
        """Held TLS exchanges exhaust the real budget before any science starts."""
        self._run_two_job_failure_scenario("model_deadline")

    def _run_two_job_failure_scenario(self, failure_mode: str) -> None:
        import asyncio
        from base64 import b64encode
        from contextlib import AsyncExitStack
        from dataclasses import replace
        from functools import partial
        from tempfile import TemporaryDirectory
        from urllib.parse import urlsplit

        import httpx
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
        from provider_core.adapters.nmr.v1.signing import SigningIdentity
        from provider_core.api import ProviderAPI
        from provider_core.api_config import ApiPublicationMaterial
        from provider_core.attempt_record import TerminalOperation
        from provider_core.delivery_client import DeliveryEndpoint
        from provider_core.delivery_store import DeliveryQueue, QueueLimits
        from provider_core.chat_errors import ChatFailed
        from provider_core.diagnostic_reporting import capture_diagnostic
        from provider_core.shared_delivery_client import SharedDeliveryClient
        from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
        from provider_core.transport import HttpTransport
        from provider_core.validation.upstream.nmr.v1.attempt_request import read_complete_body, read_fail_body
        from nmrpeak_provider.canonical_json import canonical_json_bytes
        from tests.fakes.interpreter_settings import tls_interpreter
        from tests.fakes.model_http import LoopbackHTTP, Reply, WireRequest, reply
        from tests.fakes.scientific_service import scientific_lane
        from tests.fakes.shared_api import SharedApi
        from tests.fakes.interpreter_values import HF_VALUE
        from tests.integration.test_interpreter_endpoint_fallback import _completion
        from nmr_diagnostics import project

        async def scenario():
            lane = provider_main.HF_LIFECYCLE_LANE
            kind = lane.offering.analysis_kind_ref

            api = SharedApi(
                {
                    "job:refusal": (kind, b"Interpret these peaks."),
                    "job:next": (kind, canonical_json_bytes(HF_VALUE)),
                }
            )

            signing_key = Ed25519PrivateKey.generate()

            credential = (
                canonical_json_bytes(
                    {
                        "schema_id": "nmr.provider.private_signing_credential.v1",
                        "profile": "dev-local",
                        "principal_ref": api.provider_ref,
                        "credential_ref": "credential:fixture",
                        "algorithm": "ed25519",
                        "public_key_spki_der_b64": b64encode(
                            signing_key
                            .public_key()
                            .public_bytes(
                                Encoding.DER,
                                PublicFormat.SubjectPublicKeyInfo,
                            )
                        ).decode("ascii"),
                        "private_key_pkcs8_pem": signing_key
                        .private_bytes(
                            Encoding.PEM,
                            PrivateFormat.PKCS8,
                            NoEncryption(),
                        )
                        .decode("ascii"),
                    }
                )
                + b"\n"
            )

            stopped = asyncio.Event()
            receipts = []
            failures = []
            events = []
            accepted_bodies: dict[str, bytes] = {}

            with TemporaryDirectory() as directory:
                directory = Path(directory)

                (directory / "queue").mkdir(mode=0o700)

                async with AsyncExitStack() as owners:

                    def api_reply(request: WireRequest, _index: int) -> Reply:
                        api_peer.script.append(api_reply)

                        wire = httpx.Request(
                            request.method,
                            api.origin + request.target,
                            content=request.content,
                            headers=request.headers,
                        )

                        response = api.response(wire)

                        if wire.url.path.endswith("/execution-attempts/start"):
                            started_job = json.loads(wire.content)["job_ref"]

                            if started_job == "job:next":
                                first_owner = created_sessions[0]._interpretation

                                self.assertTrue(first_owner._shared.retirement_confirmed)
                                self.assertTrue(first_owner._run_task.done())

                            events.append(("start", started_job))

                        return reply(response, headers=(("cache-control", "no-store"), ("nmr-api-topology", "web")))

                    api_peer = await LoopbackHTTP([api_reply]).start()

                    owners.push_async_callback(api_peer.close)
                    api.origin = "https://" + urlsplit(api_peer.base_url).netloc
                    identity = SigningIdentity(api.origin, "credential:fixture", signing_key)

                    publication = ApiPublicationMaterial(
                        api.origin,
                        "dev-local",
                        "web",
                        api.provider_ref,
                        1,
                        1,
                        credential,
                        api_peer.ca_bytes,
                    )

                    def new_api() -> ProviderAPI:
                        return ProviderAPI(
                            identity,
                            HttpTransport(trust=api_peer.trust, exchange_seconds=1, retirement_seconds=1),
                            expected_topology="web",
                        )

                    queue = DeliveryQueue(directory / "queue", limits=QueueLimits(8, 1048576, 8, 1048576))

                    owners.callback(queue.close)
                    earlier_claim = "First model claim. " + "x" * 500
                    explanation = "Supply the missing proton integral."

                    if failure_mode == "model_report":
                        primary_script = [
                            reply(
                                _completion(
                                    None,
                                    tool="report_interpretation_problem",
                                    arguments={"message": earlier_claim},
                                )
                            )
                        ]

                        successor_script = [
                            reply(
                                _completion(
                                    None,
                                    tool="read_interpretation_records",
                                    arguments={"records": [{"ref": "record-1"}]},
                                )
                            ),
                            reply(
                                _completion(
                                    None,
                                    tool="report_interpretation_problem",
                                    call_id="successor-report",
                                    arguments={"message": explanation},
                                )
                            ),
                        ]
                    elif failure_mode == "endpoints_exhausted":
                        unavailable = reply({"error": {"message": "PRIVATE_ENDPOINT_BODY"}}, status=503)
                        primary_script = [unavailable, unavailable]
                        successor_script = [unavailable, unavailable]
                    elif failure_mode == "model_deadline":
                        held_reply = Reply(wait_for=asyncio.Event())
                        primary_script = [held_reply]
                        successor_script = [held_reply]
                    else:
                        self.fail(f"Unsupported failure scenario: {failure_mode}")

                    primary = LoopbackHTTP(primary_script)
                    successor = LoopbackHTTP(successor_script)

                    owners.push_async_callback(primary.close)
                    owners.push_async_callback(successor.close)
                    await primary.start()
                    await successor.start()
                    (_, science, witness, _) = await owners.enter_async_context(scientific_lane("hf"))

                    configured = tls_interpreter(
                        (
                            ("primary", primary, "synthetic-primary-key"),
                            ("successor", successor, "synthetic-successor-key"),
                        ),
                        timeout_seconds=1.5 if failure_mode == "model_deadline" else 5,
                    )

                    def accepted(item):
                        events.append(("local_accept", item.job_ref))
                        accepted_bodies[item.job_ref] = item.body

                        if item.job_ref == "job:refusal":
                            self.assertEqual(["job:refusal"], list(api.started))
                            self.assertFalse((witness / "prepared").exists())
                            self.assertFalse((witness / "generated").exists())
                            self.assertIs(TerminalOperation.FAIL, item.operation)

                            (code, message, diagnostic) = read_fail_body(
                                item.body,
                                execution_attempt_ref=item.execution_attempt_ref
                            )

                            self.assertEqual("interpretation_failed", code)
                            self.assertIsNotNone(diagnostic)

                            self.assertEqual(failure_mode == "model_report", explanation in message)
                            self.assertNotIn(explanation, canonical_json_bytes(diagnostic).decode())
                            for surface in (message, canonical_json_bytes(diagnostic).decode()):
                                self.assertIn("input_interpretation", surface)

                                if failure_mode == "model_report":
                                    self.assertIn("Interpreter reported", surface)
                                else:
                                    self.assertIn("endpoints_exhausted", surface)
                                    self.assertNotIn(explanation, surface)
                                    self.assertNotIn("PRIVATE_ENDPOINT_BODY", surface)

                                self.assertNotIn("synthetic-primary-key", surface)
                                self.assertNotIn("synthetic-successor-key", surface)
                                self.assertNotIn("Private fixture reasoning.", surface)

                            receipts.append((item.job_ref, item.execution_attempt_ref, code))
                        else:
                            self.assertIs(TerminalOperation.COMPLETE, item.operation)

                            (_, content) = read_complete_body(
                                item.body,
                                execution_attempt_ref=item.execution_attempt_ref
                            )

                            self.assertTrue(content)
                            receipts.append((item.job_ref, item.execution_attempt_ref, "complete"))
                            stopped.set()

                    socket = directory / "delivery.sock"

                    inbox = SharedDeliveryInbox(
                        queue,
                        SharedDeliverySocket(socket, None),
                        request_seconds=2,
                        on_accepted=accepted,
                        on_failure=lambda cause, _context: failures.append(cause),
                    )

                    owners.push_async_callback(inbox.close)
                    await inbox.start()

                    clients = SimpleNamespace(
                        provider_ref=api.provider_ref,
                        settings=SimpleNamespace(identity=identity),
                        new_api=new_api,
                        new_delivery=lambda: SharedDeliveryClient(
                            DeliveryEndpoint(api.origin, api.provider_ref, socket),
                            publication,
                            exchange_seconds=1,
                            retirement_seconds=1,
                        ),
                    )

                    provider_policy = decode_provider_config(
                        (Path(__file__).parents[2] / "deployments/localhost/config/provider.toml").read_bytes()
                    )

                    policy = SimpleNamespace(
                        admission=provider_policy.admission,
                        service_policy=provider_policy.service_policy,
                        generations={lane.offering.implementation_ref: "fixture-generation"},
                        process=ProcessPolicy(
                            feed_seconds=0.01,
                            hello_seconds=3600,
                            observation_seconds=1,
                            recovery_seconds=90,
                            retry_max_seconds=30,
                            settle_seconds=10,
                        ),
                    )

                    startup = SimpleNamespace(policy=policy, clients=clients, interpreter=configured)

                    reporting = ReportingSettings(
                        diagnostic_categories=DiagnosticSettings(
                            job_categories=frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.EXTERNAL}),
                        ),
                    )
                    offering = provider_main._new_job_offering(
                        lane,
                        science,
                        startup,
                        partial(provider_main._report_failure, secrets=configured.diagnostic_secrets),
                        load_reporting=lambda: reporting,
                    )

                    self.assertEqual(131072, offering.maximum_terminal_bytes)

                    # Observe actual production Sessions without replacing their
                    # preparation, results, or original retirement operations.
                    created_sessions = []

                    create_session = offering.new_session

                    def observe_session() -> provider_main.NmrpeakAnalysisSession:
                        session = create_session()

                        created_sessions.append(session)

                        return session

                    offering = replace(offering, new_session=observe_session)

                    service = provider_main._new_job_service(
                        startup,
                        (offering,),
                        stopped,
                        reporting=reporting
                    )

                    try:
                        async with asyncio.timeout(20):
                            await service.serve()
                    except TimeoutError:
                        if failures:
                            raise ExceptionGroup("Provider terminal fixture failed", failures)

                        self.fail(
                            f"Provider fixture did not settle: {receipts=}; {api.started=}; "
                            f"api_paths={[(method, path) for (method, path, _) in api.calls]!r}"
                        )

                    # These are durable relay receipts, not API publication receipts.
                    self.assertEqual(["job:refusal", "job:next"], [item[0] for item in receipts])

                    self.assertLess(events.index(("local_accept", "job:refusal")), events.index(("start", "job:next")))

                    self.assertEqual(2, len({item[1] for item in receipts}))
                    self.assertEqual(2, len(created_sessions))
                    first_interpretation = created_sessions[0]._interpretation

                    self.assertTrue(first_interpretation._shared.retirement_confirmed)
                    self.assertTrue(first_interpretation._run_task.done())
                    self.assertIsNone(created_sessions[1]._interpretation._shared)

                    if failure_mode == "model_report":
                        self.assertEqual(1, len(primary.requests))
                        self.assertEqual(2, len(successor.requests))
                        initial_successor = json.loads(successor.requests[0].content)
                        history_read = json.loads(successor.requests[1].content)

                        self.assertNotIn(earlier_claim, json.dumps(initial_successor))
                        self.assertIn("unverified_interpretation_problem", json.dumps(initial_successor))
                        self.assertIn(earlier_claim, json.dumps(history_read))
                    elif failure_mode == "endpoints_exhausted":
                        self.assertEqual(2, len(primary.requests))
                        self.assertEqual(2, len(successor.requests))

                        http_failures = [
                            (visit, cause)
                            for (visit, cause) in first_interpretation._shared.failures
                            if isinstance(cause, ChatFailed) and (cause.response is not None)
                        ]

                        self.assertEqual({1, 2}, {visit for (visit, _cause) in http_failures})
                        self.assertEqual({503}, {cause.response.status for (_visit, cause) in http_failures})
                    else:
                        # Total expiry need not leave time for a successor HTTP exchange.
                        self.assertTrue(primary.request_seen.is_set())

                        retained = capture_diagnostic(
                            first_interpretation._shared.last_failure,
                            diagnostic_secrets=configured.diagnostic_secrets,
                        )

                        view = project(retained, allowed=frozenset({Sensitivity.PUBLIC}), origins=frozenset())

                        self.assertIn("TimeoutError", {node["error_type"] for node in view["nodes"]})

                    self.assertEqual(2, len(api.started))
                    self.assertTrue(api_peer.requests)

                    for request in api_peer.requests:
                        self.assertIn("signature", request.headers)
                        self.assertIn("signature-input", request.headers)

                        if request.method == "POST":
                            self.assertIn("content-digest", request.headers)

                    for job in api.inputs:
                        self.assertEqual(
                            1,
                            sum(
                                (path == f"/provider/v1/jobs/{job}/input")
                                for (_, path, _) in api.calls
                            )
                        )

                    self.assertFalse(any(path.endswith(("/complete", "/fail")) for (_, path, _) in api.calls))
                    self.assertEqual([], failures)
                    self.assertTrue(service.shutdown_ready)
                    self.assertIsNone(service.api.pending_owner)
                    self.assertTrue(service.api.retirement_confirmed)
                    self.assertIsNone(service.publisher.api.pending_owner)
                    self.assertTrue(service.publisher.api.retirement_confirmed)
                    self.assertEqual(["prepared"], (witness / "prepared").read_text().splitlines())
                    self.assertEqual(["generated"], (witness / "generated").read_text().splitlines())
                    self.assertTrue(science.available)

                    queue.close()
                    queue = DeliveryQueue(directory / "queue", limits=QueueLimits(8, 1048576, 8, 1048576))

                    owners.callback(queue.close)

                    self.assertEqual(
                        {"job:refusal": "fail", "job:next": "complete"},
                        {
                            item["job_ref"]: item["operation"]
                            for item in queue.inventory(api.origin, api.provider_ref)
                        },
                    )

                    retained = queue.next_pending(api.origin, api.provider_ref)

                    self.assertIsNotNone(retained)
                    self.assertEqual(api.started["job:refusal"], retained.execution_attempt_ref)
                    self.assertEqual("job:refusal", retained.job_ref)
                    self.assertEqual(accepted_bodies["job:refusal"], retained.body)

                    (code, message, diagnostic) = read_fail_body(
                        retained.body,
                        execution_attempt_ref=retained.execution_attempt_ref
                    )

                    self.assertEqual("interpretation_failed", code)

                    self.assertEqual(failure_mode == "model_report", explanation in message)
                    self.assertNotIn(explanation, canonical_json_bytes(diagnostic).decode())
                    for surface in (message, canonical_json_bytes(diagnostic).decode()):
                        self.assertIn("input_interpretation", surface)

                        if failure_mode != "model_report":
                            self.assertIn("endpoints_exhausted", surface)
                            self.assertNotIn("PRIVATE_ENDPOINT_BODY", surface)

                        self.assertNotIn("synthetic-primary-key", surface)
                        self.assertNotIn("synthetic-successor-key", surface)
                        self.assertNotIn("BEGIN PRIVATE KEY", surface)

                    expected_cause = (
                        "ModelReportedInterpretationProblem"
                        if failure_mode == "model_report"
                        else "InterpreterUnavailable"
                    )

                    self.assertIn(expected_cause, canonical_json_bytes(diagnostic).decode())

        asyncio.run(scenario())

    def test_startup_uses_shared_proxy_for_api_and_interpreter(self):
        from provider_core.shared_grants import SharedGrants
        from nmrpeak_provider import provider_startup

        grants = SharedGrants('nmr-api-delivery', 1000)
        policy = SimpleNamespace(api=object(), shared=grants, interpreter=object())

        with (
            patch.object(provider_startup, 'provider_config_from_document', return_value=policy),
            patch.object(provider_startup.ProviderClients, 'from_config') as clients,
            patch.object(provider_startup.InputInterpreter, 'from_directory') as interpreter,
        ):
            provider_startup.provider_startup_from_snapshot(ConfigurationSnapshot.from_toml(b''))

        clients.assert_called_once_with(policy.api, grants=grants)

        interpreter.assert_called_once_with(
            provider_startup.INTERPRETER_CONFIG_DIRECTORY,
            policy.interpreter,
            proxy_socket=str(grants.proxy_socket),
        )

    def test_deployment_process_table_remains_the_single_policy_source(self):
        root = Path(__file__).resolve().parents[2]

        from nmrpeak_provider.provider_config import decode_provider_config

        selected = decode_provider_config((root / "deployments/localhost/config/provider.toml").read_bytes())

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

        self.assertEqual(
            (90, 1, 50, 2.0),
            (
                selected.service_policy.start_window_seconds,
                selected.service_policy.start_maximum_replays,
                selected.service_policy.discovery_page_size,
                selected.execution_host.control_exchange_seconds,
            ),
        )

    def test_selected_deployments_load_explicit_reporting_policy(self) -> None:
        repository = Path(__file__).resolve().parents[2]

        application_logs = (("nmrpeak_provider", "INFO"), ("nmrpeak_runner", "INFO"))

        for deployment_configuration in (
            "deployments/localhost/config/provider.toml",
            "deployments/nmr-dapp32-com/config/provider.toml",
        ):
            with self.subTest(relative=deployment_configuration), TemporaryDirectory() as configuration_directory:
                configuration_bytes = (repository / deployment_configuration).read_bytes()
                configuration_path = Path(configuration_directory) / "provider.toml"

                configuration_path.write_bytes(configuration_bytes)
                configuration_path.chmod(0o600)
                reporting = ReportingSettings.load(configuration_path)
                provider_configuration = decode_provider_config(configuration_bytes)

                self.assertEqual("WARNING", reporting.logging_level_name)
                expected = application_logs
                if "nmr-dapp32-com" in deployment_configuration:
                    expected += (("provider_core.hello_publisher", "INFO"),)
                self.assertEqual(expected, reporting.logging_namespaces)

                self.assertEqual(
                    frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.OPERATOR}),
                    reporting.diagnostic_categories.operator_categories,
                )

                self.assertEqual(
                    frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.EXTERNAL}),
                    reporting.diagnostic_categories.job_categories,
                )

                self.assertEqual(
                    frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT}),
                    reporting.diagnostic_categories.model_categories,
                )

                self.assertEqual({"hf", "chf"}, set(provider_configuration.generations))

    def test_bad_reporting_policy_uses_emergency_reporting_before_startup(self) -> None:
        """Reject the real policy file before composing startup with its invalid logging level."""

        emergency = ReportingSettings.emergency()

        with TemporaryDirectory() as configuration_directory:
            configuration_path = Path(configuration_directory) / 'provider.toml'

            configuration_path.write_text('[logging]\n'
                'level="INVALID_FIXTURE_LEVEL"\n')

            configuration_path.chmod(0o600)

            with (
                patch.object(provider_main.ReportingSettings, "emergency", return_value=emergency),
                patch.object(provider_main, "configure_process_logging") as configure,
                patch.object(provider_main, "provider_startup_from_snapshot") as startup,
                patch.object(provider_main, "_report_failure") as report,
            ):
                result = provider_main.main(["--config", str(configuration_path)])

        self.assertEqual(1, result)
        configure.assert_not_called()
        startup.assert_not_called()
        report.assert_called_once()
        self.assertIsInstance(report.call_args.args[0], ValueError)
        self.assertIs(emergency, report.call_args.kwargs["reporting"])

    def test_provider_config_decoder_requires_valid_reporting_tables(self):
        root = Path(__file__).resolve().parents[2]
        selected = (root / "deployments/localhost/config/provider.toml").read_bytes()

        with self.assertRaises(ValueError):
            decode_provider_config(selected.replace(b"[diagnostics]\n", b"", 1))

        with self.assertRaises(ValueError):
            decode_provider_config(selected.replace(b'job = ["public", "input", "external"]', b'job = ["private"]', 1))

    def test_installed_profile_preserves_json_ready_captured_interpreter_settings(self):
        from tests.installed.scientific_service_peer import scientific_profile
        from provider_core.configuration import ConfigurationSnapshot

        root = Path(__file__).resolve().parents[2]
        raw = (root / 'deployments/localhost/config/provider.toml').read_bytes()
        configured = decode_provider_config(raw)
        profile = json.loads(json.dumps(scientific_profile(configured)))

        self.assertEqual(ConfigurationSnapshot.from_toml(raw).document['interpreter'], profile['interpreter'])

    def test_job_service_keeps_one_live_attempt_per_offering_and_exact_recovery_policy(self):
        process = ProcessPolicy(
            feed_seconds=5,
            hello_seconds=3600,
            observation_seconds=1,
            recovery_seconds=90,
            retry_max_seconds=30,
            settle_seconds=10,
        )

        configured = decode_provider_config(
            (Path(__file__).parents[2] / "deployments/localhost/config/provider.toml").read_bytes()
        )

        startup = SimpleNamespace(
            policy=SimpleNamespace(
                process=process,
                admission=configured.admission,
                service_policy=configured.service_policy,
            ),
            clients=SimpleNamespace(
                provider_ref="provider:nmrpeak-fixture",
                new_api=lambda: None,
                new_delivery=lambda: None
            ),
            interpreter=SimpleNamespace(diagnostic_secrets=("fixture-key",)),
        )

        stopping = object()

        offerings = tuple(
            JobOffering(
                announcement=provider_main.AnalysisOffering(kind, 'NMRPeak fixture'),
                host=object(),
                consumer_id=consumer,
                generation='generation',
                new_session=Mock(),
                input_pre_start_delay_seconds=Mock(return_value=0),
            )
            for (kind, consumer) in (
                ('mol_from_1h_peaks', 'lane:nmrpeak-hf'),
                ('mol_from_1h_13c_formula', 'lane:nmrpeak-chf'),
            )
        )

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
                settle_seconds=10,
                start_window_seconds=90,
                start_maximum_replays=1,
                discovery_page_size=50,
            ),
            arguments["policy"],
        )

        self.assertEqual(2, arguments["limits"].maximum_attempts)
        self.assertEqual(65536, arguments["limits"].maximum_input_bytes)
        self.assertEqual(262144, arguments["limits"].maximum_control_bytes)
        self.assertEqual(262144, arguments["limits"].maximum_pending_terminal_bytes)

        service = service_factory.return_value

        service.scopes = {
            offering.announcement.analysis_kind_ref: RecoveryScope(
                'https://api.example',
                'provider:nmrpeak-fixture',
                offering.consumer_id,
                offering.generation
            )
            for offering in offerings
        }

        service.claims.live_owners.return_value = ()
        selected = arguments['offerings']

        self.assertIs(offerings[0].new_session, selected[0].new_session)
        self.assertIs(offerings[0].input_pre_start_delay_seconds, selected[0].input_pre_start_delay_seconds)
        self.assertTrue(selected[0].ready())
        self.assertTrue(selected[1].ready())

        held = SimpleNamespace(scope=service.scopes['mol_from_1h_peaks'], shutdown_ready=True)
        service.claims.live_owners.return_value = (held,)

        self.assertFalse(selected[0].ready())
        self.assertTrue(selected[1].ready())

        service.claims.live_owners.return_value = (
            held,
            SimpleNamespace(scope=service.scopes['mol_from_1h_13c_formula']),
        )

        self.assertFalse(selected[0].ready())
        self.assertFalse(selected[1].ready())

        service.claims.live_owners.return_value = ()

        self.assertTrue(selected[0].ready())
        self.assertTrue(selected[1].ready())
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
        from functools import partial
        from tempfile import TemporaryDirectory

        factory = Factory("model", None)

        interpreter = configured_interpreter(
            (factory,),
            (SimpleNamespace(configuration_id="model", api_key="fixture-key"),),
            interpreter_policy(interpretation_timeout_seconds=30),
        )

        startup = SimpleNamespace(
            policy=SimpleNamespace(
                admission=decode_provider_config(
                    (Path(__file__).parents[2] / "deployments/localhost/config/provider.toml").read_bytes()
                ).admission,
                generations={"hf": "hf-generation", "chf": "chf-generation"},
                process=SimpleNamespace(feed_seconds=5),
            ),
            clients=SimpleNamespace(
                settings=SimpleNamespace(identity=SimpleNamespace(origin="https://api.example")),
                provider_ref="provider:nmrpeak-fixture",
            ),
            interpreter=interpreter,
        )

        lanes = (provider_main.HF_LIFECYCLE_LANE, provider_main.CHF_LIFECYCLE_LANE)
        sciences = tuple(SimpleNamespace(host=object(), available=True) for _ in lanes)

        offerings = tuple(
            provider_main._new_job_offering(
                lane,
                science,
                startup,
                report_failure=lambda *_args, **_kwargs: None,
                load_reporting=ReportingSettings,
            )
            for (lane, science) in zip(lanes, sciences, strict=True)
        )

        self.assertTrue(offerings[0].ready())
        self.assertTrue(offerings[1].ready())
        self.assertEqual(131072, offerings[0].maximum_terminal_bytes)
        self.assertEqual(131072, offerings[1].maximum_terminal_bytes)
        sciences[0].available = False

        self.assertFalse(offerings[0].ready())
        self.assertTrue(offerings[1].ready())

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

        with TemporaryDirectory() as directory:
            selected_path = Path(directory) / "provider.toml"
            source_path = Path(__file__).resolve().parents[2] / "deployments/localhost/config/provider.toml"
            original = source_path.read_bytes()

            changed = (
                original
                .replace(b'level = "WARNING"', b'level = "ERROR"', 1)
                .replace(
                    b'job = ["public", "input", "external"]',
                    b'job = ["public"]',
                    1
                )
            )

            self.assertNotEqual(original, changed)
            selected_path.write_bytes(original)
            loader = partial(ReportingSettings.load, selected_path)

            with patch("nmrpeak_provider.provider_main.NmrpeakAnalysisSession") as sessions:
                offering = provider_main._new_job_offering(
                    lanes[0],
                    SimpleNamespace(host=object()),
                    startup,
                    lambda *_args, **_kwargs: None,
                    load_reporting=loader,
                )

                offering.new_session()
                reporting_update_path = selected_path.with_name("provider.toml.next")

                reporting_update_path.write_bytes(changed)
                reporting_update_path.replace(selected_path)
                offering.new_session()

        first_reporting = sessions.call_args_list[0].kwargs["reporting"]
        next_reporting = sessions.call_args_list[1].kwargs["reporting"]

        self.assertEqual("WARNING", first_reporting.logging_level_name)
        self.assertEqual("ERROR", next_reporting.logging_level_name)

        self.assertEqual(
            frozenset({Sensitivity.PUBLIC, Sensitivity.INPUT, Sensitivity.EXTERNAL}),
            first_reporting.diagnostic_categories.job_categories,
        )

        self.assertEqual(
            frozenset({Sensitivity.PUBLIC}),
            next_reporting.diagnostic_categories.job_categories,
        )

        self.assertEqual(interpreter.diagnostic_secrets, sessions.call_args_list[0].kwargs["diagnostic_secrets"])
        self.assertIs(first_reporting, sessions.call_args_list[0].kwargs["report_failure"].keywords["reporting"])
        self.assertIs(next_reporting, sessions.call_args_list[1].kwargs["report_failure"].keywords["reporting"])
