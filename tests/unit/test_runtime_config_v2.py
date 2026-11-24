"""Separate provider API inputs from host-owned shared socket settings."""

from dataclasses import replace
from pathlib import Path
import unittest

from nmrpeak_provider import provider_config

TEMPLATE = b'''schema_id = "nmrpeak.provider.runtime_config.v4"
[api]
origin = "https://api.example.test"
profile = "run"
topology = "web"
provider_ref = "provider:nmrpeak"
credential_file = "/run/credentials/first.json"
exchange_seconds = 5
retirement_seconds = 5
[shared]
project = "fixture"
gid = 1234
[process]
startup_policy = "partial"
feed_interval_seconds = 5
hello_interval_seconds = 3600
shutdown_drain_seconds = 330
forced_join_seconds = 10
inventory_maximum_pages = 20
observation_interval_seconds = 1
observation_gap_seconds = 90
observation_retry_max_seconds = 30
[runner]
connect_seconds = 30
ready_seconds = 600
validate_seconds = 30
generate_seconds = 600
retire_seconds = 20
[interpreter]
interpretation_timeout_seconds = 240
'''
FROZEN_ID = "sha256:" + "1" * 64
POLICY = provider_config.decode_provider_template(TEMPLATE)
RUNTIME = provider_config.render_provider_runtime_config(
    POLICY, frozen_generation_id=FROZEN_ID, api_proxy_socket="/routes/selected/proxy.sock",
    outbox_socket="/outbox/http.sock",
)


class RuntimeConfigTests(unittest.TestCase):
    def test_scientific_policy_roundtrip_and_retry_refusal(self):
        configured = provider_config.decode_provider_runtime_config(RUNTIME)
        self.assertEqual(configured.policy.runner.backend, "process")
        self.assertEqual(configured.policy.runner.scientific_retry, 0)
        self.assertEqual(configured.policy.runner.close_seconds, 5)
        explicit = TEMPLATE.replace(b"[runner]", b'[runner]\nbackend = "process"\nclose_seconds = 7\nscientific_retry = 0')
        policy = provider_config.decode_provider_template(explicit)
        rendered = provider_config.render_provider_runtime_config(
            policy, frozen_generation_id=FROZEN_ID, api_proxy_socket="/route/proxy.sock", outbox_socket="/outbox.sock",
        )
        self.assertEqual(provider_config.decode_provider_runtime_config(rendered).policy.runner, policy.runner)
        with self.assertRaisesRegex(provider_config.ProviderConfigurationRejected, "Thread execution is not qualified"):
            provider_config.decode_provider_template(explicit.replace(b'backend = "process"', b'backend = "thread"'))
        with self.assertRaisesRegex(provider_config.ProviderConfigurationRejected, "Thread execution is not qualified"):
            provider_config.decode_provider_runtime_config(rendered.replace(b'backend = "process"', b'backend = "thread"'))
        for field in (b"scientific_retry = 1", b"scientific_retry = true", b'backend = "auto"',
                      b'backend = []', b'backend = {}', b"close_seconds = 0", b"close_seconds = inf"):
            with self.subTest(field=field), self.assertRaises(provider_config.ProviderConfigurationRejected):
                provider_config.decode_provider_template(TEMPLATE.replace(b"[runner]", b"[runner]\n" + field))

    def test_startup_policy_is_explicit_and_preserved_by_runtime_projection(self):
        for selection in ("all", "partial"):
            policy = provider_config.decode_provider_template(
                TEMPLATE.replace(b'startup_policy = "partial"', f'startup_policy = "{selection}"'.encode()))
            rendered = provider_config.render_provider_runtime_config(
                policy, frozen_generation_id=FROZEN_ID, api_proxy_socket="/route/proxy.sock", outbox_socket="/outbox.sock")
            self.assertEqual(selection, provider_config.decode_provider_runtime_config(rendered).policy.process.startup_policy)
        for replacement in (b"", b'startup_policy = "best-effort"', b"startup_policy = true"):
            with self.subTest(replacement=replacement), self.assertRaises(provider_config.ProviderConfigurationRejected):
                provider_config.decode_provider_template(TEMPLATE.replace(b'startup_policy = "partial"', replacement))

    def test_operator_example_and_generated_runtime(self):
        raw = (Path(__file__).parents[2] / "config/provider.toml.example").read_bytes()
        self.assertEqual(provider_config.decode_provider_template(raw).shared_project, "replace-me")
        self.assertEqual(provider_config.decode_provider_template(raw).shared_gid, 1000)
        configured = provider_config.decode_provider_runtime_config(RUNTIME)
        self.assertEqual(configured.policy, replace(
            POLICY, shared_project=None, shared_gid=None, api=provider_config.captured_api_fields(POLICY.api)))
        self.assertEqual(configured.frozen_generation_id, FROZEN_ID)
        self.assertEqual(configured.api_proxy_socket, "/routes/selected/proxy.sock")
        self.assertEqual(configured.outbox_socket, "/outbox/http.sock")
        self.assertNotIn(b"[shared]", RUNTIME)
        self.assertNotIn(b"/run/credentials/first.json", RUNTIME)
        with self.assertRaises(ValueError):
            provider_config.decode_provider_runtime_config(TEMPLATE)
        with self.assertRaises(ValueError):
            provider_config.decode_provider_template(RUNTIME)

    def test_identity_covers_settings_and_captured_credential(self):
        files = {"provider.toml": RUNTIME, "grants/key": b"first key"}
        identity = provider_config.runtime_config_id(files)
        changed = provider_config.render_provider_runtime_config(
            POLICY, frozen_generation_id=FROZEN_ID, api_proxy_socket="/other/proxy.sock",
            outbox_socket="/outbox/http.sock",
        )
        self.assertNotEqual(identity, provider_config.runtime_config_id(files | {"provider.toml": changed}))
        self.assertNotEqual(identity, provider_config.runtime_config_id(files | {"grants/key": b"rotated key"}))

    def test_api_and_socket_paths_are_absolute(self):
        raw = TEMPLATE.replace(b"/run/credentials/first.json", b"relative.json")
        with self.assertRaises(ValueError):
            provider_config.decode_provider_template(raw)
        for raw in (RUNTIME.replace(b"/routes/selected/proxy.sock", b"relative.sock"),
                    RUNTIME.replace(b"/outbox/http.sock", b"relative.sock")):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                provider_config.decode_provider_runtime_config(raw)

    def test_shared_grant_identity_is_admitted(self):
        for raw in (TEMPLATE.replace(b'project = "fixture"', b'project = "Invalid Project"'),
                    TEMPLATE.replace(b"gid = 1234", b"gid = 0")):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                provider_config.decode_provider_template(raw)

    def test_no_static_binding_compatibility_and_bounded_observation(self):
        with self.assertRaises(ValueError):
            provider_config.decode_provider_template(TEMPLATE.replace(b"runtime_config.v4", b"runtime_config.v2"))
        with self.assertRaises(ValueError):
            provider_config.decode_provider_runtime_config(
                RUNTIME.replace(b"observation_gap_seconds = 90", b"observation_gap_seconds = 0"),
            )

    def test_recovery_gap_is_independent_of_backoff_cap(self):
        self.assertEqual(POLICY.process.observation.gap_seconds, 90)
        self.assertEqual(POLICY.process.observation.retry_max_seconds, 30)
        with self.assertRaises(ValueError):
            provider_config.decode_provider_template(TEMPLATE.replace(
                b"observation_gap_seconds", b"observation_retry_initial_seconds"))

    def test_input_targets_are_stable_and_separate(self):
        first = provider_config.api_input_target("/host/private/credential.json")
        second = provider_config.api_input_target("/host/private/ca.pem")
        self.assertEqual(first.parent, provider_config.API_INPUT_ROOT)
        self.assertNotEqual(first, second)
        self.assertEqual(first, provider_config.api_input_target("/host/private/credential.json"))
