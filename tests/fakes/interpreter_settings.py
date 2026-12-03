"""Compose real SDK settings around scripted services or local TLS peers."""

from pathlib import Path
from tempfile import TemporaryDirectory

from provider_core.interpreter_settings import InterpreterSettings
from nmrpeak_provider.input_interpreter import InputInterpreter
from nmrpeak_provider.interpreter_policy import InterpreterPolicy, conversation_policy


def configured_interpreter(factories, specs, policy):
    settings = InterpreterSettings(
        factories,
        policy=conversation_policy(policy.interpretation_timeout_seconds)
        | {
            'reject_combined_messages_and_tools_over_bytes': min(
                factory.context_bytes
                for factory in factories
            ),
        },
        secrets=tuple(
            spec.api_key
            for spec in specs
        ),
    )

    return InputInterpreter(settings, tuple(spec.configuration_id for spec in specs))


def tls_interpreter(endpoints, *, timeout_seconds):
    """Capture real key and CA files, then remove them before conversation I/O."""

    with TemporaryDirectory() as directory:
        root = Path(directory)

        for (name, server, key) in endpoints:
            (root / (name + '.toml')).write_text(
                f'url = "{server.base_url}/chat/completions"\n'
                f'model = "{name}"\n'
                f'key_file = "{name}.key"\n'
                f'ca_file = "{name}.pem"\n'
            )

            key_path = root / (name + '.key')

            key_path.write_text(key)
            key_path.chmod(0o600)
            (root / (name + '.pem')).write_bytes(server.ca_bytes)

        return InputInterpreter.from_directory(
            root,
            InterpreterPolicy(interpretation_timeout_seconds=timeout_seconds),
            proxy_socket=None
        )
