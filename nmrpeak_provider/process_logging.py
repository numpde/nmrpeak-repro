"""Configure stderr logging at provider and runner process entry points."""

from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostic_text import configure_logging


def reporting_settings() -> ReportingSettings:
    """Capture Peak's code-owned application and dependency thresholds."""

    return ReportingSettings(
        logging_level_name="WARNING",
        logging_namespaces=(("nmrpeak_provider", "INFO"), ("nmrpeak_runner", "INFO")),
    )


def configure_process_logging(reporting: ReportingSettings) -> None:
    """Delegate process-wide stderr setup to the shared logging owner.

    Application namespaces emit INFO; dependencies default to WARNING.
    Call only from executable entry points, which own the process-wide sink.
    """

    configure_logging(reporting.logging_level_name, namespaces=reporting.logging_namespaces)
