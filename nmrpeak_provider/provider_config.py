"""Admit the selected deployment policy; SDK owners admit API and service policy."""

from dataclasses import dataclass
import math
from pathlib import Path

from provider_core.configuration import ConfigurationSnapshot
from provider_core.service_admission import ServiceAdmissionSettings
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.shared_grants import SharedGrants

from .interpreter_policy import InterpreterPolicy
from .native_policy import RETIREMENT_SECONDS

CONFIG_PATH = Path("/config/provider.toml")
API_CREDENTIAL_PATH = Path("/run/secrets/nmrpeak-provider/credential.json")
INTERPRETER_CONFIG_DIRECTORY = Path("/run/interpreter/nmrpeak-provider")
LIFETIME_ROOT = Path("/run/provider-lifetime")
HF_SOCKET_PATH = "/run/nmrpeak-provider/hf/session.sock"
CHF_SOCKET_PATH = "/run/nmrpeak-provider/chf/session.sock"


class ProviderConfigurationRejected(ValueError):
    """The selected deployment cannot safely compose this scientific service."""


@dataclass(frozen=True, slots=True)
class ProcessPolicy:
    """Keep the deployment's process intervals in their original TOML shape."""

    feed_seconds: float
    hello_seconds: float
    observation_seconds: float
    recovery_seconds: float
    retry_max_seconds: float
    settle_seconds: float

    def __post_init__(self) -> None:
        for value in (
            self.feed_seconds,
            self.hello_seconds,
            self.observation_seconds,
            self.recovery_seconds,
            self.retry_max_seconds,
            self.settle_seconds,
        ):
            if (type(value) not in {int, float}) or not math.isfinite(value) or (value <= 0):
                raise ProviderConfigurationRejected("process intervals must be positive finite seconds")


@dataclass(frozen=True, slots=True)
class RunnerDeadlines:
    """Native startup/retirement and scientific operation allowances."""

    connect_seconds: float
    ready_seconds: float
    validate_seconds: float
    generate_seconds: float
    retire_seconds: float
    close_seconds: float = 5

    def __post_init__(self) -> None:
        for value in (
            self.connect_seconds,
            self.ready_seconds,
            self.validate_seconds,
            self.generate_seconds,
            self.retire_seconds,
            self.close_seconds,
        ):
            if (type(value) not in {int, float}) or not math.isfinite(value) or (value <= 0):
                raise ProviderConfigurationRejected("NMRPeak runner deadlines must be positive finite seconds")


@dataclass(frozen=True)
class ProviderPolicy:
    api: dict
    admission: ServiceAdmissionSettings
    shared: SharedGrants
    process: ProcessPolicy
    runner: RunnerDeadlines
    interpreter: InterpreterPolicy
    generations: dict[str, str]


def decode_provider_config(raw: bytes) -> ProviderPolicy:
    return provider_config_from_document(ConfigurationSnapshot.from_toml(raw).document)


def provider_config_from_document(document) -> ProviderPolicy:
    expected = {"api", "shared", "service", "process", "runner", "interpreter", "generations", "logging", "diagnostics"}

    if not (set(document) == expected):
        raise ProviderConfigurationRejected("Provider TOML requires exactly api, shared, service, process, runner, interpreter, generations, logging and diagnostics tables")

    try:
        ReportingSettings.from_config(document)
    except (KeyError, TypeError, ValueError) as cause:
        raise ProviderConfigurationRejected(
            "Cannot configure NMRPeak reporting: use valid logging levels and diagnostic category lists."
        ) from cause

    runner = RunnerDeadlines(**document["runner"])

    if runner.retire_seconds < RETIREMENT_SECONDS:
        raise ProviderConfigurationRejected(f"runner.retire_seconds must cover the {RETIREMENT_SECONDS}-second native retirement allowance")

    generations = document["generations"]

    if (
        (set(generations) != {"hf", "chf"}) or
        any(
            ((type(value) is not str) or (not value))
            for value in generations.values()
        )
    ):
        raise ProviderConfigurationRejected("generations must name the HF and CHF SDK recovery scopes")

    shared = SharedGrants(**document["shared"])

    if shared != SharedGrants("nmr-api-delivery", 1000):
        raise ProviderConfigurationRejected("shared must match the checked-in nmr-api-delivery socket grants and group 1000")

    return ProviderPolicy(
        api=document["api"],
        admission=ServiceAdmissionSettings.from_config(document["service"]),
        shared=shared,
        process=ProcessPolicy(**document["process"]),
        runner=runner,
        interpreter=InterpreterPolicy(**document["interpreter"]),
        generations=generations,
    )
