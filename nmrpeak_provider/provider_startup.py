"""Capture direct deployment inputs once, before entering resource lifetimes."""

from dataclasses import dataclass
from os import PathLike

from provider_core.provider_clients import ProviderClients
from provider_core.startup_file import read_startup_file

from .input_interpreter import InputInterpreter
from .provider_config import CONFIG_PATH, INTERPRETER_CONFIG_DIRECTORY, ProviderPolicy, decode_provider_config


@dataclass(frozen=True)
class ProviderStartup:
    policy: ProviderPolicy
    clients: ProviderClients
    interpreter: InputInterpreter


def load_provider_startup(config_path: str | PathLike[str] = CONFIG_PATH) -> ProviderStartup:
    policy = decode_provider_config(read_startup_file(config_path, maximum_bytes=65536))

    return ProviderStartup(
        policy=policy,
        clients=ProviderClients.from_config(policy.api, grants=policy.shared),
        interpreter=InputInterpreter.from_directory(
            INTERPRETER_CONFIG_DIRECTORY,
            policy.interpreter,
            proxy_socket=str(policy.shared.proxy_socket)
        ),
    )
