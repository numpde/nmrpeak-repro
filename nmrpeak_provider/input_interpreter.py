"""Translate bounded freeform NMR prose into validated model requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import logging
import json
from os import PathLike
import unicodedata

from .diagnostic_text import diagnostic_text
from provider_core.conversation import ToolFinished, independent_interruption_failure
from provider_core.chat_errors import ChatFailed
from provider_core.contribution_errors import ScientificRejection
from provider_core.diagnostics import failure_evidence
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.type_requirements import require_type
from provider_core.transport import HttpResponse
from provider_core.task_boundary import contain_task_exit

from provider_core.interpreter import (
    InterpretationFailed,
    InterpretationInputRejected,
    ModelReportedInterpretationProblem,
    ModelWindowExpired,
)

from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints

from .interpreter import (
    InterpreterProtocolError,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    InterpreterTool,
    ReportedInputProblem,
    _ScientificRejection,
    _dispatch,
    _read_prompt,
    _SYSTEM_PROMPT_PATH,
)

from .lifecycle_lane import LifecycleLane  # Retain eager lane-policy initialization.
from . import interpretation_capability

from .openai_chat_interpreter import interpreter_tools
from .interpreter_policy import InterpreterPolicy, conversation_policy

from .product_input import (
    InputRejected,
    InputRejectionReason,
    SUPPORTED_MULTIPLICITIES,
    is_structured_source,
)

from .provider_events import (
    InterpreterEndpointFailed,
    InterpreterRoute,
    bounded_exception_type,
    render_provider_event,
)

from .text_provenance import UserProvidedText

MAX_FREEFORM_INPUT_BYTES = 16_384
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InputInterpreter:
    """Share captured prose services and their retry delays across both lanes."""

    settings: InterpreterSettings = field(repr=False, compare=False)
    configuration_ids: tuple[str, ...]

    @classmethod
    def from_directory(
        cls: type[InputInterpreter],
        directory: str | PathLike[str],
        policy: InterpreterPolicy,
        *,
        proxy_socket: str | None,
    ) -> InputInterpreter:
        """Capture definitions and private material once through the shared owner."""
        endpoints = read_interpreter_endpoints(directory)

        settings = InterpreterSettings.from_config(
            {
                "endpoints": endpoints,
                "transport": {
                    "proxy_socket": proxy_socket,
                    "retirement_seconds": 5,
                    "request_bytes": 1024 * 1024,
                    "response_bytes": 256 * 1024,
                    "error_response_bytes": 16 * 1024,
                },
                "policy": conversation_policy(policy.interpretation_timeout_seconds),
            }
        )

        return cls(settings, tuple(endpoint["configuration_id"] for endpoint in endpoints))

    @property
    def diagnostic_secrets(self) -> tuple[str, ...]:
        """Supply configured keys to diagnostic projections before truncation."""

        return self.settings.diagnostic_secrets

    def new_session(self, *, reporting: ReportingSettings):
        """Adopt interpretation with the Attempt's fixed reporting snapshot."""

        return InterpretationSession(self, reporting=reporting)

    def prose_retry_seconds(self, source: bytes) -> float:
        """Defer prose only when every configured service has asked to wait."""
        delay = min((service.retry_seconds for service in self.settings.services), default=0.0)

        if delay <= 0:
            return 0.0

        try:
            if is_structured_source(source):
                return 0.0

            _admit_source_text(source)
        except InputRejected:
            # The original preparation path owns reporting invalid input. It
            # needs no prose service and must remain eligible during an outage.
            return 0.0

        return delay


class InterpretationSession:
    """Retain one Attempt's model owner and original interpretation task."""

    def __init__(self, configured, *, reporting: ReportingSettings):
        require_type(reporting, ReportingSettings)
        self.reporting = reporting
        self._configured = configured
        self._shared = None
        self._run_task = None
        self._run_observed = False
        self.interruption_failure = None
        self.diagnostic_failure = None
        self._closed = False

    @property
    def diagnostic_secrets(self):
        return self._configured.diagnostic_secrets

    async def retire(self):
        """Stop model I/O; the enclosing analysis owner also settles science."""
        self._closed = True

        if self._shared is not None:
            await self._shared.retire()

    async def join(self):
        """Observe the original task after its model and scientific owners settle."""

        if self._run_task is None:
            return

        cancellation_count = asyncio.current_task().cancelling()

        try:
            await asyncio.shield(self._run_task)
        except asyncio.CancelledError as interruption:
            if (
                (asyncio.current_task().cancelling() != cancellation_count) or
                (not self._closed) or
                not self._run_task.cancelled()
            ):
                raise

            if not self._run_observed:
                self.interruption_failure = independent_interruption_failure(interruption)

                if self.interruption_failure is None:
                    try:
                        self._run_task.result()
                    except asyncio.CancelledError as original:
                        self.interruption_failure = independent_interruption_failure(original)

                self._run_observed = True

                if self.interruption_failure is not None:
                    raise self.interruption_failure
        except BaseException:
            if not self._run_observed:
                self._run_observed = True

                raise

    async def validate_freeform_input_async(
        self,
        *,
        source,
        lane,
        validate_input,
        execution_attempt_ref,
        record_diagnostic=None,
    ):
        if self._closed or (self._shared is not None):
            raise RuntimeError("Cannot interpret input: this Attempt's interpretation session already ran or is retiring")

        source_text = _admit_source_text(source)
        capability = interpretation_capability._InterpretationCapability(lane, self.diagnostic_secrets)

        try:
            messages = [
                {"role": "system", "content": _read_prompt(_SYSTEM_PROMPT_PATH)},
                {"role": "user", "content": _read_prompt(capability.interpreter_prompt_path)},
                {"role": "user", "content": source_text},
            ]
        except (OSError, UnicodeError, ValueError) as error:
            raise InterpreterUnavailable(InterpreterUnavailableReason.PROMPT_UNAVAILABLE) from error

        tools = interpreter_tools(
            submit_description=interpretation_capability._SUBMIT_DESCRIPTION,
            value_schema=interpretation_capability._value_schema_for(lane),
            report_description=interpretation_capability._REPORT_DESCRIPTION,
        )

        self._shared = self._configured.settings.new_interpreter(reporting=self.reporting)

        async def dispatch(name, arguments, *, not_after):
            try:
                candidate = _dispatch(name, arguments, capability=capability)
                runner_input = lane.bind_runner_input(candidate)

                if asyncio.get_running_loop().time() >= not_after:
                    raise ModelWindowExpired()

                outcome = await validate_input(runner_input, start_not_after=not_after)
            except ReportedInputProblem as report:
                raise ModelReportedInterpretationProblem(
                    model_summary="A previous model could not produce a source-faithful interpretation."
                ) from report
            except (InterpreterProtocolError, ScientificRejection) as rejection:
                raise _ScientificRejection(rejection) from rejection

            return ToolFinished(outcome)

        async def constraints(tool, field, *, not_after):
            path = "value.model_input.spectra.1H.peaks.items.multiplicity"

            if (tool == InterpreterTool.SUBMIT_INTERPRETATION) and (field == path):
                return {
                    "field": path,
                    "allowed_values": sorted(SUPPORTED_MULTIPLICITIES),
                    "note": "Copy the source label; do not substitute a supported value.",
                }

            return NotImplemented

        self._run_task = asyncio.create_task(
            contain_task_exit(
                self._shared.run,
                messages,
                tools,
                dispatch,
                describe_constraints=constraints,
            )
        )

        try:
            result = await asyncio.shield(self._run_task)
        except asyncio.CancelledError:
            raise
        except InterpretationInputRejected as failure:
            self._run_observed = True

            raise InterpreterUnavailable(InterpreterUnavailableReason.INPUT_REJECTED) from failure
        except InterpretationFailed as failure:
            self._run_observed = True

            self._report_failures(failure.failures, execution_attempt_ref, record_diagnostic)
            visited = max((visit for (visit, _) in failure.failures), default=0)
            route = self._configured.configuration_ids[:visited]
            unavailable = InterpreterUnavailable(InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED, route)

            unavailable.add_note(
                diagnostic_text(
                    json.dumps(
                        failure_evidence(failure, secrets=self.diagnostic_secrets, reporting=self.reporting),
                        ensure_ascii=True,
                    ),
                    secrets=self.diagnostic_secrets,
                    limit=8192,
                )
            )

            self._report_route(
                InterpreterRoute(
                    execution_attempt_ref=execution_attempt_ref,
                    disposition=unavailable.reason.value,
                    configuration_id=None,
                    attempted_configuration_ids=route,
                ),
                warning=True,
            )

            # Correction records remain protected; never send them to the model or caller.
            facts = [
                {"visit": visit, "turn": turn, "kind": "correction_rejected"}
                for (visit, turn, _) in failure.correction_failures
            ]

            if facts:
                unavailable.add_note(json.dumps({"corrections": facts}, ensure_ascii=True))

            raise unavailable from failure
        except BaseException:
            self._run_observed = True

            self._report_failures(self._shared.failures, execution_attempt_ref, record_diagnostic)
            raise

        self._run_observed = True

        self._report_failures(result.failures, execution_attempt_ref, record_diagnostic)
        route = self._configured.configuration_ids[: result.model_visit]

        self._report_route(
            InterpreterRoute(
                execution_attempt_ref=execution_attempt_ref,
                disposition="accepted",
                configuration_id=route[-1],
                attempted_configuration_ids=route,
            )
        )

        return result.value

    def _report_route(self, event, *, warning=False):
        try:
            log = _LOG.warning if warning else _LOG.info

            log("%s", render_provider_event(event))
        except Exception as failure:
            if self.diagnostic_failure is None:
                self.diagnostic_failure = failure

    def _report_failures(self, failures, execution_attempt_ref, record_diagnostic):
        events = [(visit, failure, None) for (visit, failure) in failures]

        events.extend((visit, failure, f"turn_{turn}") for (visit, turn, failure) in self._shared.correction_failures)

        for (visit, failure, state) in events:
            try:
                original = getattr(failure, "original", failure)
                reason = "correction_rejected" if state else bounded_exception_type(original)
                status = None

                if type(original) is ChatFailed:
                    if (
                        (type(original.reason) is str) and
                        (
                            original.reason
                            in {
                                "retirement_unconfirmed",
                                "request_limit",
                                "request_cancelled",
                                "exchange_failed",
                                "http_status",
                                "completion_limit",
                                "invalid_response",
                                "model_deadline",
                            }
                        )
                    ):
                        reason = original.reason

                    response = original.response

                    if (
                        (type(response) is HttpResponse) and
                        (type(response.status) is int) and
                        (100 <= response.status <= 599)
                    ):
                        status = response.status

                event = InterpreterEndpointFailed(
                    execution_attempt_ref=execution_attempt_ref,
                    configuration_id=self._configured.configuration_ids[visit - 1],
                    failure_kind="correction" if state else "interpreter_failure",
                    failure_reason=reason,
                    failure_state=state,
                    http_status=status,
                )

                rendered = render_provider_event(event)
            except Exception as failure:
                if self.diagnostic_failure is None:
                    self.diagnostic_failure = failure

                continue

            if record_diagnostic is not None:
                try:
                    record_diagnostic(rendered)
                except Exception as failure:
                    if self.diagnostic_failure is None:
                        self.diagnostic_failure = failure

            try:
                _LOG.warning("%s", rendered)
            except Exception as failure:
                if self.diagnostic_failure is None:
                    self.diagnostic_failure = failure


def _admit_source_text(source: bytes) -> UserProvidedText:
    if type(source) is not bytes:
        raise TypeError("Freeform input must be exact bytes")

    if not source:
        raise InputRejected(InputRejectionReason.EMPTY_INPUT)

    if len(source) > MAX_FREEFORM_INPUT_BYTES:
        raise InputRejected(InputRejectionReason.DOCUMENT_TOO_LARGE)

    try:
        text = source.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise InputRejected(InputRejectionReason.INVALID_UTF8) from error

    if any(
        (
            (character == "\x00") or
            ((unicodedata.category(character) in {"Cc", "Cf"}) and (character not in {"\n", "\t"}))
        )
        for character in text
    ):
        raise InputRejected(InputRejectionReason.DISALLOWED_CONTROL)

    return UserProvidedText(text)
