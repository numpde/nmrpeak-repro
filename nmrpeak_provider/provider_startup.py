"""Admit the host-captured runtime inputs through the installed SDK parsers.

The host publishes an immutable, read-only tree with its existing named-user ACL
for the provider UID. These operator-owned snapshots deliberately use NMR's
bounded reader rather than the SDK default root/runtime-owned file policy.
SDK binding and credential admission remain the only format authorities.
"""

from dataclasses import dataclass, replace
import json
import re
from pathlib import Path

from provider_core.api_config import ApiPublicationMaterial, ApiSettings, api_settings_with_material
from provider_core.startup_file import StartupFileRejected, read_startup_file

from .local_input import LocalInputFailureReason, LocalInputSnapshotError, read_bounded_regular_file
from . import provider_config
from .provider_config import CONFIG_PATH, ProviderRuntimeConfig, decode_provider_runtime_config


@dataclass(frozen=True, slots=True)
class ProviderStartup:
    configured: ProviderRuntimeConfig
    settings: ApiSettings
    provider_ref: str
    publication: ApiPublicationMaterial


def read_startup_input(path, *, maximum_bytes, label, secret=False):
    """Read a host-admitted snapshot; both secret and public files share its ACL.

    secret is the SDK reader callback's privacy classification. Source privacy,
    snapshot ownership and read-only grants are enforced by the host publisher;
    reading here never changes permissions or falls back to the original path.
    """
    try:
        return read_bounded_regular_file(Path(path), maximum_bytes=maximum_bytes)
    except LocalInputSnapshotError as cause:
        reason = {
            LocalInputFailureReason.UNREADABLE: "the captured file could not be read and closed successfully",
            LocalInputFailureReason.NOT_REGULAR: "the captured input is not a regular file",
            LocalInputFailureReason.TOO_LARGE: f"the captured file exceeds the {maximum_bytes}-byte limit",
        }[cause.reason]
        raise StartupFileRejected(f"Cannot read {label}: {reason}.", cause=cause) from None


def read_captured_api_input(path, *, maximum_bytes, secret=False):
    label = "captured API credential" if secret else "captured API trust input"
    target = Path(path)
    if secret:
        if target != provider_config.API_CREDENTIAL_PATH:
            raise StartupFileRejected("Cannot read API credential: the file is not the provider's direct credential grant.")
        return read_startup_file(target, maximum_bytes=maximum_bytes, secret=True)
    if target.parent != provider_config.API_INPUT_ROOT or re.fullmatch(r"[0-9a-f]{64}", target.name) is None:
        raise StartupFileRejected(f"Cannot read {label}: the API input is not a captured grant.")
    return read_startup_input(target, maximum_bytes=maximum_bytes, label=label, secret=secret)


def load_provider_configuration(config_path=CONFIG_PATH):
    """Validate the immutable deployment document before acquiring runtime ownership."""
    return decode_provider_runtime_config(read_startup_input(
        config_path, maximum_bytes=65536, label="NMRPeak runtime configuration",
    ))


def load_provider_startup(configured):
    """Read captured API grants using the already validated deployment."""
    settings, provider_ref, publication = load_captured_api(configured.policy.api, configured.api_proxy_socket)
    return ProviderStartup(configured, settings, provider_ref, publication)


def load_captured_api(api, proxy_socket):
    """Admit API settings and preserve the exact publication inputs once."""
    settings, provider_ref, publication = api_settings_with_material(api, read_captured_api_input)
    settings = replace(settings, http=replace(settings.http, proxy_socket=proxy_socket))
    return settings, provider_ref, publication


def load_maintenance_api(proxy_socket):
    """Admit the exact API inputs captured for one journal operation."""
    raw = read_startup_input(CONFIG_PATH.parent / "api.json", maximum_bytes=65536, label="captured API settings")
    return load_captured_api(json.loads(raw), proxy_socket)
