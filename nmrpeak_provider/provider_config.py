"""Admit the selected deployment policy; SDK owners admit API and service policy."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from provider_core.configuration import ConfigurationSnapshot
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.job_service import JobServicePolicy
from provider_core.policy_defaults import policy_default
from provider_core.service_admission import ServiceAdmissionSettings
from provider_core.shared_grants import SharedGrants
from provider_core.time_limits import require_positive_seconds

from .native_policy import RETIREMENT_SECONDS

if TYPE_CHECKING:
    from typing import Any

CONFIG_PATH = Path("/config/provider.toml")
INTERPRETER_CONFIG_DIRECTORY = Path("/run/interpreter/nmrpeak-provider")
LIFETIME_ROOT = Path("/run/provider-lifetime")
HF_SOCKET_PATH = "/run/nmrpeak-provider/hf/session.sock"
CHF_SOCKET_PATH = "/run/nmrpeak-provider/chf/session.sock"


class ProviderConfigurationRejected(ValueError):  # ruffer: ignore[ruff-N818] -- Published configuration exception.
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
        """Admit finite positive scheduler intervals before service startup."""

        for interval_seconds in (
            self.feed_seconds,
            self.hello_seconds,
            self.observation_seconds,
            self.recovery_seconds,
            self.retry_max_seconds,
            self.settle_seconds,
        ):
            if not (
                (type(interval_seconds) in {int, float}) and math.isfinite(interval_seconds) and (interval_seconds > 0)
            ):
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
        """Admit finite positive allowances before starting native work."""

        for deadline_seconds in (
            self.connect_seconds,
            self.ready_seconds,
            self.validate_seconds,
            self.generate_seconds,
            self.retire_seconds,
            self.close_seconds,
        ):
            if not (
                (type(deadline_seconds) in {int, float}) and math.isfinite(deadline_seconds) and (deadline_seconds > 0)
            ):
                raise ProviderConfigurationRejected("NMRPeak runner deadlines must be positive finite seconds")


@dataclass(frozen=True, slots=True)
class ProcessHostPolicy:
    """Bound exchanges with the NMRPeak process host from the captured TOML."""

    control_exchange_seconds: float = policy_default("process_host", "control_exchange_seconds")

    def __post_init__(self) -> None:
        try:
            require_positive_seconds(self.control_exchange_seconds)
        except (TypeError, ValueError) as cause:
            raise ProviderConfigurationRejected(
                "process host control exchange timeout must be positive finite seconds within native wait limits"
            ) from cause


@dataclass(frozen=True)
class ProviderPolicy:
    """Keep the admitted table vocabulary at the startup composition boundary."""

    api: dict  # ruffer: ignore[generic-variable] -- Published policy field.
    admission: ServiceAdmissionSettings  # ruffer: ignore[generic-variable] -- Published policy field.
    shared: SharedGrants  # ruffer: ignore[generic-variable] -- Published policy field.
    process: ProcessPolicy  # ruffer: ignore[generic-variable] -- Published policy field.

    service_policy: JobServicePolicy

    execution_host: ProcessHostPolicy
    runner: RunnerDeadlines  # ruffer: ignore[generic-variable] -- Published policy field.
    interpreter: Mapping[str, Any]
    generations: dict[str, str]


def decode_provider_config(config_bytes: bytes) -> ProviderPolicy:
    """Decode one complete TOML input through the shared snapshot owner."""

    return provider_config_from_document(ConfigurationSnapshot.from_toml(config_bytes).document)


def provider_config_from_document(config_document: Mapping[str, Any]) -> ProviderPolicy:
    """Admit one captured document without acquiring another revision."""

    expected_tables = {
        "api",
        "shared",
        "service",
        "process",
        "runner",
        "interpreter",
        "generations",
        "logging",
        "diagnostics",
        "execution",
    }

    if not ((set(config_document) - {"execution"}) == (expected_tables - {"execution"})):
        raise ProviderConfigurationRejected("Provider TOML requires api, shared, service, process, runner, interpreter, generations, logging and diagnostics tables")

    execution = config_document.get("execution", {})
    host = execution.get("host", {}) if type(execution) is dict else None

    if (
        (type(execution) is not dict) or
        (set(execution) - {"host"}) or
        (type(host) is not dict) or
        (set(host) - {"control_exchange_seconds"})
    ):
        raise ProviderConfigurationRejected("execution may configure only execution.host.control_exchange_seconds")

    try:
        ReportingSettings.from_config(config_document)
    except (KeyError, TypeError, ValueError) as reporting_failure:
        raise ProviderConfigurationRejected(
            "Cannot configure NMRPeak reporting: use valid logging levels and diagnostic category lists."
        ) from reporting_failure

    runner_deadlines = RunnerDeadlines(**config_document["runner"])

    if not (runner_deadlines.retire_seconds >= RETIREMENT_SECONDS):
        raise ProviderConfigurationRejected(f"runner.retire_seconds must cover the {RETIREMENT_SECONDS}-second native retirement allowance")

    generations = config_document["generations"]

    if not (
        (set(generations) == {"hf", "chf"}) and
        all(
            ((type(generation_name) is str) and generation_name)
            for generation_name in generations.values()
        )
    ):
        raise ProviderConfigurationRejected("generations must name the HF and CHF SDK recovery scopes")

    shared_grants = SharedGrants(**config_document["shared"])

    interpreter = config_document['interpreter']

    if (
        not isinstance(interpreter, Mapping) or
        (
            set(interpreter) != {'policy', 'transport', 'max_freeform_input_bytes'}
        )
    ):
        raise ProviderConfigurationRejected('interpreter must contain max_freeform_input_bytes and the policy and transport tables')

    if not (shared_grants == SharedGrants("nmr-api-delivery", 1000)):
        raise ProviderConfigurationRejected("shared must match the checked-in nmr-api-delivery socket grants and group 1000")

    process = ProcessPolicy(**config_document["process"])
    service_policy_document = config_document["service"].get("policy", {})

    service_policy = JobServicePolicy(
        feed_seconds=process.feed_seconds,
        hello_seconds=process.hello_seconds,
        observation_seconds=process.observation_seconds,
        drain_retry_seconds=process.retry_max_seconds,
        settle_seconds=process.settle_seconds,
        **service_policy_document,
    )

    return ProviderPolicy(
        api=config_document["api"],
        admission=ServiceAdmissionSettings.from_config(config_document["service"]),
        shared=shared_grants,
        process=process,
        service_policy=service_policy,
        execution_host=ProcessHostPolicy(**host),
        runner=runner_deadlines,
        interpreter=interpreter,
        generations=generations,
    )
