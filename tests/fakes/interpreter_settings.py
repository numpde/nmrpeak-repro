"""Compose real SDK settings around scripted services or local TLS peers."""

from pathlib import Path
from tempfile import TemporaryDirectory
from functools import cache

from provider_core.configuration import ConfigurationSnapshot
from provider_core.interpreter_settings import InterpreterSettings
from nmrpeak_provider.input_interpreter import InputInterpreter


@cache
def _interpreter_defaults():
    config_path = Path(__file__).resolve().parents[2] / 'deployments/localhost/config/provider.toml'

    return ConfigurationSnapshot.from_toml(config_path.read_bytes()).document['interpreter']


def interpreter_policy(*, interpretation_timeout_seconds):
    configured = _interpreter_defaults()

    return {
        'max_freeform_input_bytes': configured['max_freeform_input_bytes'],
        'transport': dict(configured['transport']),
        'policy': {**configured['policy'], 'interpretation_budget_seconds': interpretation_timeout_seconds},
    }


def configured_interpreter(factories, specs, policy):
    settings = InterpreterSettings(
        factories,
        policy=policy['policy']
        | {
            'reject_combined_messages_and_tools_over_bytes': min(
                policy['policy']['reject_combined_messages_and_tools_over_bytes'],
                *(
                    factory.context_bytes
                    for factory in factories
                ),
            ),
        },
        secrets=tuple(
            spec.api_key
            for spec in specs
        ),
    )

    return InputInterpreter(
        settings,
        tuple(
            spec.configuration_id
            for spec in specs
        ),
        policy['max_freeform_input_bytes']
    )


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
            interpreter_policy(interpretation_timeout_seconds=timeout_seconds),
            proxy_socket=None
        )
