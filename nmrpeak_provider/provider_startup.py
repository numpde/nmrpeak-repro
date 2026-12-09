"""Capture direct deployment inputs once, before entering resource lifetimes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from provider_core.provider_clients import ProviderClients

if TYPE_CHECKING:
    from provider_core.configuration import ConfigurationSnapshot

from .input_interpreter import InputInterpreter
from .provider_config import INTERPRETER_CONFIG_DIRECTORY, ProviderPolicy, provider_config_from_document


@dataclass(frozen=True)
class ProviderStartup:
    policy: ProviderPolicy
    clients: ProviderClients
    interpreter: InputInterpreter


def provider_startup_from_snapshot(configuration_snapshot: ConfigurationSnapshot) -> ProviderStartup:
    """Compose startup resources from the root snapshot that admitted reporting."""

    policy = provider_config_from_document(configuration_snapshot.document)

    return ProviderStartup(
        policy=policy,
        clients=ProviderClients.from_config(policy.api, grants=policy.shared),
        interpreter=InputInterpreter.from_directory(
            INTERPRETER_CONFIG_DIRECTORY,
            policy.interpreter,
            proxy_socket=str(policy.shared.proxy_socket)
        ),
    )
