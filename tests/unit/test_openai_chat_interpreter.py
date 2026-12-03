"""Check Peak's endpoint capture and SDK factory composition."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from provider_core.api_config import ApiConfigurationRejected
from provider_core.interpreter_settings import InterpreterSettings

from nmrpeak_provider.input_interpreter import InputInterpreter
from nmrpeak_provider.interpreter_policy import InterpreterPolicy


class EndpointCaptureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def endpoint(self, filename, *, key, url="https://example.test/v1/chat/completions"):
        (self.root / filename).write_text(f'url = "{url}"\n'
            f'model = "fixture"\n'
            f'key_file = "{key}"\n')

    def test_filename_order_and_separate_keys_are_preserved(self):
        self.endpoint("20-second.toml", key="second.key")
        self.endpoint("10-first.toml", key="first.key")
        (self.root / "first.key").write_text("first-key\n")
        (self.root / "second.key").write_text("second-key\n")
        (self.root / "first.key").chmod(0o600)
        (self.root / "second.key").chmod(0o600)

        with patch.object(InterpreterSettings, 'from_config', wraps=InterpreterSettings.from_config) as configure:
            specs = InputInterpreter.from_directory(
                self.root,
                InterpreterPolicy(interpretation_timeout_seconds=30),
                proxy_socket='/run/nmr-api-proxy/proxy.sock',
            )

        self.assertEqual('/run/nmr-api-proxy/proxy.sock', configure.call_args.args[0]['transport']['proxy_socket'])

        self.assertEqual(list(specs.configuration_ids), ["10-first", "20-second"])
        self.assertEqual(list(specs.diagnostic_secrets), ["first-key", "second-key"])
        factories = specs.settings.services

        self.assertEqual(len(factories), 2)
        self.assertTrue(all((0 < factory.context_bytes < (1024 * 1024)) for factory in factories))
        self.assertNotIn("first-key", repr(specs))

    def test_hidden_endpoint_and_captured_keys_follow_shared_owner(self):
        self.endpoint(".first.toml", key="credential")
        key = self.root / "credential"

        key.write_bytes(b"private-fixture-key\r\n")
        key.chmod(0o600)

        configured = InputInterpreter.from_directory(
            self.root,
            InterpreterPolicy(interpretation_timeout_seconds=30),
            proxy_socket=None
        )

        key.unlink()
        (self.root / ".first.toml").unlink()
        carrier = configured.settings.services[0](exchange_seconds=5, connect_seconds=2)

        self.assertEqual((".first",), configured.configuration_ids)
        self.assertEqual("private-fixture-key", carrier.spec.api_key)
        self.assertNotIn("private-fixture-key", repr(configured))

    def test_invalid_definition_keeps_raw_bytes_out_of_public_error(self):
        for raw in (b"private-marker\xff", b'key_file = "../private-marker"'):
            with self.subTest(raw=raw):
                (self.root / "first.toml").write_bytes(raw)

                with self.assertRaises((ValueError, TypeError)) as caught:
                    InputInterpreter.from_directory(
                        self.root,
                        InterpreterPolicy(interpretation_timeout_seconds=30),
                        proxy_socket=None
                    )

                self.assertNotIn("private-marker", str(caught.exception))

    def test_missing_or_symlinked_key_is_rejected(self):
        self.endpoint("first.toml", key="first.key")

        with self.assertRaises(ValueError):
            InputInterpreter.from_directory(
                self.root,
                InterpreterPolicy(interpretation_timeout_seconds=30),
                proxy_socket=None
            )

        (self.root / "real.key").write_text("secret")
        (self.root / "first.key").symlink_to("real.key")

        with self.assertRaises(ValueError):
            InputInterpreter.from_directory(
                self.root,
                InterpreterPolicy(interpretation_timeout_seconds=30),
                proxy_socket=None
            )

    def test_ambient_tls_keylog_is_rejected_without_creating_it(self):
        self.endpoint("first.toml", key="first.key")
        (self.root / "first.key").write_text("secret")
        (self.root / "first.key").chmod(0o600)
        keylog = self.root / "keylog"

        with patch.dict(os.environ, {"SSLKEYLOGFILE": str(keylog)}):
            with self.assertRaises(ApiConfigurationRejected):
                InputInterpreter.from_directory(
                    self.root,
                    InterpreterPolicy(interpretation_timeout_seconds=30),
                    proxy_socket=None
                )

        self.assertFalse(keylog.exists())

    def test_legacy_inline_credentials_are_rejected(self):
        (self.root / "first.toml").write_text(
            'id = "first"\n'
            'base_url = "https://example.test/v1"\n'
            'model = "fixture"\n'
            'api_key = "private-marker"\n'
        )

        with self.assertRaises(KeyError) as caught:
            InputInterpreter.from_directory(
                self.root,
                InterpreterPolicy(interpretation_timeout_seconds=30),
                proxy_socket=None
            )

        self.assertNotIn("private-marker", str(caught.exception))
