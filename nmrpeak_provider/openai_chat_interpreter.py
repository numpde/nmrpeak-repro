"""Capture provider-owned model endpoints and compose shared SDK carriers."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
import ssl

from provider_core.api_config import https_trust
from provider_core.chat import ChatEndpointFactory, ChatEndpointSpec
from provider_core.startup_file import read_startup_file

from nmrpeak_provider.interpreter import require_interpreter_configuration_id
from nmrpeak_provider.interpreter_policy import MAX_INTERPRETER_CONFIG_BYTES, MAX_INTERPRETER_ENDPOINTS
from nmrpeak_provider.interpreter_settings import parse_endpoint_settings


_MAX_CONFIG_DIRECTORY_ENTRIES = 32
_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_ERROR_RESPONSE_BYTES = 16 * 1024
_RETIREMENT_SECONDS = 5


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenAIChatEndpointSpec:
    configuration_id: str
    url: str = field(repr=False)
    api_key: str = field(repr=False)
    model: str
    reasoning_effort: str | None = None
    trust: ssl.SSLContext = field(repr=False, compare=False)

    def __post_init__(self):
        require_interpreter_configuration_id(self.configuration_id)
        # The shared carrier is the authority for canonical URL and header limits.
        ChatEndpointSpec(configuration_id=self.configuration_id, model=self.model,
                         url=self.url, api_key=self.api_key, reasoning_effort=self.reasoning_effort)
        if not isinstance(self.trust, ssl.SSLContext):
            raise TypeError("Interpreter endpoint requires verified TLS trust.")


def load_openai_chat_endpoint_specs(directory: str | Path, /) -> tuple[OpenAIChatEndpointSpec, ...]:
    """Read ordered endpoint files and let the SDK admit each sibling key.

    This uses the Chef/Mol startup pattern. Files are captured once at startup;
    replacing several endpoint files is not an atomic configuration update.
    """
    directory = Path(directory)
    try:
        entries = tuple(islice(directory.iterdir(), _MAX_CONFIG_DIRECTORY_ENTRIES + 1))
        selected = sorted(path for path in entries if path.suffix == ".toml")
        if len(entries) > _MAX_CONFIG_DIRECTORY_ENTRIES or not 1 <= len(selected) <= MAX_INTERPRETER_ENDPOINTS:
            raise ValueError("Interpreter directory must contain one to four TOML endpoints and at most 32 entries.")
        result = []
        for path in selected:
            settings = parse_endpoint_settings(read_startup_file(path, maximum_bytes=MAX_INTERPRETER_CONFIG_BYTES))
            key_bytes = read_startup_file(directory / settings["key_file"], maximum_bytes=MAX_INTERPRETER_CONFIG_BYTES, secret=True)
            if not key_bytes.isascii():
                raise ValueError("Interpreter API key must contain ASCII text.")
            api_key = key_bytes.decode("ascii").removesuffix("\n")
            ca_file = settings.get("ca_file")
            ca_bytes = None if ca_file is None else read_startup_file(directory / ca_file, maximum_bytes=1024 * 1024)
            trust = https_trust(ca_bytes, label="interpreter")
            result.append(OpenAIChatEndpointSpec(
                configuration_id=path.stem, url=settings["url"], api_key=api_key,
                model=settings["model"], reasoning_effort=settings.get("reasoning_effort"), trust=trust,
            ))
        return tuple(result)
    except (UnicodeError, OSError, ssl.SSLError) as error:
        raise ValueError("Cannot load the provider interpreter endpoint inputs.") from error


def endpoint_factories(specs: tuple[OpenAIChatEndpointSpec, ...]):
    """Bind TLS and credentials while the SDK chooses each model's time window."""
    return tuple(
        ChatEndpointFactory(
            spec=ChatEndpointSpec(configuration_id=spec.configuration_id, model=spec.model,
                                  url=spec.url, api_key=spec.api_key, reasoning_effort=spec.reasoning_effort),
            trust=spec.trust, retirement_seconds=_RETIREMENT_SECONDS,
            request_bytes=_MAX_REQUEST_BYTES, response_bytes=_MAX_RESPONSE_BYTES,
            error_response_bytes=_MAX_ERROR_RESPONSE_BYTES,
        )
        for spec in specs
    )


def interpreter_tools(*, submit_description: str, value_schema: dict, report_description: str) -> list[dict]:
    """Advertise Peak's current typed submission and unverified report actions."""
    return [
        {"type": "function", "function": {"name": "submit_interpretation", "description": submit_description,
          "parameters": {"type": "object", "properties": {"value": value_schema},
                         "required": ["value"], "additionalProperties": False}}},
        {"type": "function", "function": {"name": "report_interpretation_problem", "description": report_description,
          "parameters": {"type": "object", "properties": {"message": {"type": "string"}},
                         "required": ["message"], "additionalProperties": False}}},
    ]
