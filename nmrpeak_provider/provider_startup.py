"""Capture direct deployment inputs once, before entering resource lifetimes."""

from dataclasses import dataclass

from provider_core.provider_clients import ProviderClients
from provider_core.startup_file import read_startup_file

from .input_interpreter import InputInterpreter
from .openai_chat_interpreter import load_openai_chat_endpoint_specs
from .provider_config import CONFIG_PATH, INTERPRETER_CONFIG_DIRECTORY, ProviderPolicy, decode_provider_config


@dataclass(frozen=True)
class ProviderStartup:
    policy: ProviderPolicy
    clients: ProviderClients
    interpreter: InputInterpreter


def load_provider_startup(config_path=CONFIG_PATH):
    policy = decode_provider_config(read_startup_file(config_path, maximum_bytes=65536))
    return ProviderStartup(
        policy=policy, clients=ProviderClients.from_config(policy.api, grants=policy.shared),
        interpreter=InputInterpreter(load_openai_chat_endpoint_specs(INTERPRETER_CONFIG_DIRECTORY), policy.interpreter),
    )
