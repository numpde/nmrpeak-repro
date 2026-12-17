"""Bind service Attempts to SDK science and receive reports before result release."""

import asyncio
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
import logging
import time

from provider_core.analysis import (
    AnalysisFailure,
    AnalysisOutcomeUnresolved,
    AnalysisSuccess,
    ObservedWorkerCrash,
    PreparedAnalysis,
)

from provider_core.attempt_record import MAX_EVIDENCE_BYTES, ProtectedEvidence
from provider_core.contribution import NoInput
from provider_core.contribution_errors import ScientificRejection
from provider_core.diagnostics import failure_evidence_json
from provider_core.diagnostics import operator_redactor
from provider_core.diagnostic_reporting import ReportingSettings, capture_diagnostic
from provider_core.type_requirements import require_type
from provider_core.payload import EncodedPayload
from nmr_diagnostics import DiagnosticError, DiagnosticSnapshot, Sensitive, Sensitivity, sensitivity

from provider_core.hosting import (
    DispatchState,
    NotAdmitted,
    Outcome,
    ResultConsumption,
    ResultState,
    StartDeadlineExpired,
    settle_cleanup,
)

from provider_core.interpreter import InterpretationFailed, ModelReportedInterpretationProblem, ModelWindowExpired
from provider_core.process_wire import RemoteScienceError
from provider_core.submission import Submission
from provider_core.task_boundary import contain_task_exit

from .diagnostic_text import diagnostic_text
from .interpreter import InterpreterUnavailable, ReportedInputProblem
from .failure_contract import ClassifiedPreparationFailure, FailureContractError, ProviderFailureCode

from .input_issue_message import (
    render_candidate_token_rejection,
    render_direct_scientific_rejection,
    render_source_issue,
)

from .nmrpeak_science import NmrpeakContribution
from .preparation_failure_policy import FailureKind
from .product_input import InputRejected, is_structured_source, parse_job_input

from .product_result import (
    RESULT_CODEC,
    HF_RESULT_IDENTITY,
    CHF_RESULT_IDENTITY,
    ProviderResultFacts,
    canonical_result_bytes,
)

from .scientific_contract import HF_SCIENTIFIC_CONTRACT_ID, CHF_SCIENTIFIC_CONTRACT_ID
from .text_provenance import ProviderDiagnosticText

_LOG = logging.getLogger(__name__)


class NmrpeakAnalysisSession:
    """Own one acknowledged Attempt while its offering retains the loaded model.

    Its reporting snapshot and captured secrets remain fixed across prose,
    scientific calls, crash observation and subsequent failure publication.
    """

    def __init__(
        self,
        offering,
        interpreter,
        scope,
        *,
        report_failure,
        reporting: ReportingSettings,
        diagnostic_secrets
    ):
        require_type(reporting, ReportingSettings)
        self.reporting = reporting
        self.diagnostic_secrets = tuple(diagnostic_secrets)

        (self.scope, self.offering, self.interpreter) = (scope, offering, interpreter)
        self._report_failure = report_failure
        self._acknowledged = self._prepared = self._request = None
        self._phase = "new"
        self._closed = False
        self._interpretation = interpreter.new_session(reporting=reporting)
        self._analysis = None
        self._submissions = []
        self._consumers = []
        self._observation = None
        self._native_observation_failure = None
        self._candidate_digest = None
        self._received_report = None
        self._retirement = None

    @property
    def diagnostic_failure(self):
        return getattr(self._interpretation, "diagnostic_failure", None)

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._closed or (self._phase != "new"):
            raise ValueError("Cannot prepare analysis: this session already owns an Attempt")

        lane = self.offering.lane

        if (
            (acknowledged.start.input != instructions.identity) or
            (acknowledged.admission.analysis_kind_ref != lane.offering.analysis_kind_ref) or
            (acknowledged.admission.provider_ref != self.scope.provider_ref) or
            (acknowledged.start.scope != self.scope)
        ):
            raise ValueError("Cannot prepare analysis: Attempt input, lane or generation differs")

        (self._acknowledged, self._phase) = (acknowledged, "preparing")
        structured = True

        try:
            structured = is_structured_source(instructions.specification_bytes)

            if structured:
                parsed = parse_job_input(
                    instructions.specification_bytes,
                    lane.offering,
                    diagnostic_secrets=self.diagnostic_secrets,
                )

                validated = await self._validate_input(
                    lane.bind_runner_input(parsed),
                    report_condition=report_condition
                )
            else:
                validated = await self._interpretation.validate_freeform_input_async(
                    source=instructions.specification_bytes,
                    lane=lane,
                    validate_input=partial(self._validate_input, report_condition=report_condition),
                    execution_attempt_ref=acknowledged.admission.execution_attempt_ref,
                )
        except InputRejected as rejection:
            return self._failure(
                FailureKind.DIRECT_SOURCE_ISSUE,
                render_source_issue(rejection.issue, structured=structured),
                reason=rejection.reason.value,
                pointer=rejection.issue.pointer,
            )
        except ScientificRejection as rejection:
            if rejection.code != "token_limit_exceeded":
                raise

            return self._failure(
                FailureKind.DIRECT_RUNNER_REJECTED,
                render_direct_scientific_rejection(),
                reason=rejection.code
            )
        except InterpreterUnavailable as failure:
            return self._failure(
                FailureKind.INTERPRETER_UNAVAILABLE,
                cause=failure,
            )

        if type(validated) is AnalysisFailure:
            return validated

        self._request = validated
        self._prepared = PreparedAnalysis(self._evidence("prepared", candidate_sha256=self._candidate_digest))
        self._phase = "prepared"

        return self._prepared

    def _submit(self, method, scientific_input, states, report_condition, *, start_not_after=None):
        if self._closed:
            raise ValueError("Cannot begin science: this Attempt session is retiring")

        report_condition.require_execution()
        policy = self.offering.operation_policy(self._phase)
        start_deadline = time.monotonic() + policy.queue_stop_request_seconds

        if start_not_after is not None:
            start_deadline = min(start_deadline, start_not_after)

        if self._analysis is None:
            try:
                self._analysis = self.offering.open_analysis(reporting=self.reporting)
            except BaseException as cause:
                self.offering.withdraw(cause)
                raise

        call = self.offering.call(method)

        submission = Submission.from_call(
            analysis_executor=self._analysis,
            call_binding=call,
            scientific_input=scientific_input,
            states=states,
            reservation_ref=self._analysis.reservation(allocation=self.offering.hosted.allocation),
            operation_policy=policy,
            start_not_after=start_deadline,
        )

        self._observation = None
        self._native_observation_failure = None
        self._received_report = None

        self._submissions.append(submission)
        report_condition.require_execution()

        try:
            operation = submission.submit()
        except StartDeadlineExpired as cause:
            if start_not_after is not None:
                raise ModelWindowExpired() from cause

            return self._not_started("Scientific work did not start before its original operation start deadline.")
        except BaseException as cause:
            self.offering.withdraw(cause)
            raise

        if isinstance(operation, NotAdmitted):
            self._observation = operation

            return self._not_started("Scientific work was not admitted. No calculation was started by this submission.")

        return (call, submission)

    async def _observe(self, submission):
        try:
            self._observation = await self._wait_for_science(submission.operation)
        except asyncio.CancelledError:
            raise
        except AnalysisOutcomeUnresolved:
            # Local escalation already owns retirement; it cannot prove a crash.
            raise
        except RemoteScienceError as cause:
            self.offering.withdraw(cause)

            # Re-observation consults SDK-owned facts without replaying work.
            # A channel fault cannot erase an already confirmed outcome.
            self._observation = await submission.operation.observe(after=None, wait_seconds=0)

            if not _scientific_method_did_not_start(self._observation) and (self._observation.outcome is None):
                if not self._observation.stop_requested:
                    await self._observe_worker_exit(cause)

                raise AnalysisOutcomeUnresolved(
                    "Scientific observation was lost before completion was confirmed; retain the original submission"
                ) from cause
        except BaseException as cause:
            self.offering.withdraw(cause)

            if isinstance(cause, Exception):
                await self._observe_worker_exit(cause)

            raise

        if _scientific_method_did_not_start(self._observation):
            return self._observation

        if self._observation.outcome is None:
            cause = AnalysisOutcomeUnresolved(
                "Scientific work was stopped without a confirmed calculation result"
                if self._observation.stop_requested
                else "Scientific completion is unknown; retain the original submission"
            )

            self.offering.withdraw(cause)

            if not self._observation.stop_requested:
                await self._observe_worker_exit(cause)

            raise cause

        return self._observation

    async def _wait_for_science(self, operation):
        """Escalate an original SDK stop request that science cannot honor."""
        stop_not_after = None
        self._observation = await operation.observe(after=None, wait_seconds=0)

        while not self._observation.finished:
            remaining = 1

            if self._observation.allowance_expired:
                if stop_not_after is None:
                    stop_not_after = time.monotonic() + self.offering.deadlines.close_seconds

                remaining = min(remaining, stop_not_after - time.monotonic())

                if remaining <= 0:
                    if self._observation.outcome is None:
                        cause = AnalysisOutcomeUnresolved(
                            "Scientific work did not settle after its stop allowance; "
                            "the original allocation is retiring and calculation completion is unknown"
                        )
                    else:
                        cause = TimeoutError(
                            "Scientific outcome is known, but the operation did not finish "
                            "after its stop allowance; the original allocation is retiring"
                        )

                    self.offering.withdraw(cause)
                    self.offering.request_retirement()

                    if self._observation.outcome is not None:
                        return self._observation

                    raise cause

            self._observation = await operation.observe(
                after=self._observation.revision,
                wait_seconds=remaining,
            )

        return self._observation

    async def _observe_worker_exit(self, cause):
        host = self.offering.host
        native = getattr(host, "native", None)

        if native is None:
            return

        try:
            await host.observe_exit(wait_seconds=min(4, self.offering.deadlines.retire_seconds / 2))
        except Exception as observation_failure:
            self._native_observation_failure = observation_failure

        if host.session.original_exit is not None:
            raise ObservedWorkerCrash.from_session(
                self._acknowledged,
                phase=self._phase,
                owner=self,
                runner=host.session,
                evidence=self._evidence("native_exit"),
                cause=cause,
                reporting=self.reporting,
                diagnostic_secrets=self.diagnostic_secrets,
            ) from cause

    async def _validate_input(self, model_input, *, report_condition, start_not_after=None):
        admitted = self._submit(
            self.offering.contribution_type.prepare,
            model_input,
            {},
            report_condition,
            start_not_after=start_not_after,
        )

        if type(admitted) is AnalysisFailure:
            return admitted

        (call, submission) = admitted
        observed = await self._observe(submission)

        if _scientific_method_did_not_start(observed):
            # repo-check: retain-type-guard -- Translate only a confirmed start-deadline refusal and preserve its original cause.
            if (
                (start_not_after is not None) and
                (len(observed.failures) == 1) and
                (observed.failures[0].phase == "start") and
                isinstance(observed.failures[0].cause, StartDeadlineExpired)
            ):
                raise ModelWindowExpired() from observed.failures[0].cause

            return self._not_started("Scientific preparation did not start. Generation did not start.")

        if observed.outcome is Outcome.REJECTED:
            # repo-check: retain-type-guard -- Only token-limit refusal is correctable; other scientific failures keep their own outcome and cause.
            if (
                observed.finished and
                (len(observed.failures) == 1) and
                (observed.failures[0].phase == "calculation") and
                isinstance(observed.failures[0].cause, ScientificRejection) and
                (observed.failures[0].cause.code == "token_limit_exceeded")
            ):
                raise ScientificRejection(
                    "token_limit_exceeded",
                    render_candidate_token_rejection()
                ) from observed.failures[0].cause

            return self._scientific_failure(
                "scientific_rejected",
                "Scientific preparation was refused. Generation did not start."
            )

        if observed.outcome is Outcome.FAILED:
            return self._scientific_failure(
                "scientific_failed",
                "Scientific preparation failed. Generation did not start."
            )

        if observed.result_state is not ResultState.AVAILABLE:
            return self._scientific_failure(
                "result_reporting_failed",
                "Scientific preparation completed, but its report is unavailable. Generation did not start.",
            )

        prepared = None

        async def receive(payload):
            nonlocal prepared
            call.decode_result(payload)
            prepared = await NmrpeakContribution.prepared.reference(call, submission.operation)
            self._candidate_digest = "sha256:" + sha256(submission.invocation.payload).hexdigest()

        consumer = await self._receive(submission, observed, receive)

        if type(consumer) is AnalysisFailure:
            return consumer

        # The preparation report is now service-owned; its state has a separate
        # SDK lifetime. Release this report before reserving generation capacity.
        try:
            control = consumer.release

            if control is None:
                control = consumer.operation.release_result(consumer.result)

            await self._settle_scientific_cleanup(control)
        except asyncio.CancelledError:
            raise
        except Exception as cause:
            return self._scientific_failure(
                "result_reporting_failed",
                "Scientific preparation completed, but its result could not be settled. Generation did not start.",
                cause=cause,
            )
        except BaseException as cause:
            self.offering.withdraw(cause)
            raise

        if self.offering.retirement_requested:
            return self._scientific_failure(
                "result_reporting_failed",
                "Scientific preparation completed, but its model allocation is retiring. Generation did not start.",
            )

        return prepared

    async def execute(self, prepared, *, report_condition):
        if self._closed or (self._phase != "prepared") or (prepared is not self._prepared):
            raise ValueError("Cannot execute analysis: prepared handle is not current for this session")

        request = self._request
        self._prepared = self._request = None
        self._phase = "running"

        admitted = self._submit(
            NmrpeakContribution.generate,
            NoInput(),
            {NmrpeakContribution.candidate: request},
            report_condition,
        )

        if type(admitted) is AnalysisFailure:
            return admitted

        (call, submission) = admitted
        observed = await self._observe(submission)

        if _scientific_method_did_not_start(observed):
            return self._not_started("The model calculation did not start. No candidate result is available.")

        if observed.outcome is Outcome.FAILED:
            return self._scientific_failure(
                "scientific_failed",
                "The model calculation failed. No candidate result is available."
            )

        if observed.outcome is Outcome.REJECTED:
            return self._scientific_failure(
                "scientific_rejected",
                "The model calculation was refused. No candidate result is available."
            )

        if observed.result_state is not ResultState.AVAILABLE:
            return self._scientific_failure(
                "result_reporting_failed",
                "The model calculation completed, but its result could not be reported.",
            )

        outcome = None

        async def receive(payload):
            nonlocal outcome
            generated = call.decode_result(payload)
            hf = (self.offering.lane.offering.implementation_ref == "hf")

            facts = ProviderResultFacts(
                HF_RESULT_IDENTITY if hf else CHF_RESULT_IDENTITY,
                HF_SCIENTIFIC_CONTRACT_ID if hf else CHF_SCIENTIFIC_CONTRACT_ID,
                generated.checkpoint_ref,
                generated.image_input_ref,
            )

            result = canonical_result_bytes(list(generated.smiles), facts)

            outcome = AnalysisSuccess(
                result=EncodedPayload(codec=RESULT_CODEC, value=result),
                evidence=self._evidence(
                    "result",
                    candidate_sha256=self._candidate_digest,
                    result_sha256="sha256:" + sha256(result).hexdigest(),
                ),
            )

            self._phase = "finished"

        transferred = await self._receive(submission, observed, receive)

        if type(transferred) is AnalysisFailure:
            return transferred

        # AttemptExecutor must capture this complete report before retirement
        # can encounter child-result release failure. Do not release it here.
        return outcome

    async def _receive(self, submission, observed, receive):
        accepted_failure = None

        async def accept(payload):
            nonlocal accepted_failure
            self._received_report = payload

            try:
                await receive(payload)
            except Exception as cause:
                # Acceptance means possession of the exact bytes and necessary
                # failure evidence, not successful public report construction.
                accepted_failure = self._reporting_failure(cause)

        try:
            consumer = ResultConsumption(
                operation=submission.operation,
                result=observed.require_result(),
                receive=accept
            )

            self._consumers.append(consumer)
            await consumer.wait_for_acceptance()
        except asyncio.CancelledError:
            raise
        except BaseException as cause:
            self.offering.withdraw(cause)

            if isinstance(cause, Exception):
                return self._reporting_failure(cause)

            raise

        return accepted_failure if accepted_failure is not None else consumer

    def _reporting_failure(self, cause):
        message = (
            "Scientific preparation completed, but its report could not be transferred or used. Generation did not start."
            if self._phase == "preparing"
            else "The model calculation completed, but its result could not be transferred or reported."
        )

        return self._scientific_failure("result_reporting_failed", message, cause=cause)

    def _not_started(self, message):
        if (
            (self._observation is not None) and
            (
                isinstance(self._observation, NotAdmitted) or not _permits_model_reuse(self._observation)
            )
        ):
            self.offering.withdraw(self._observation)

        error = self._failure_diagnostic("scientific_not_started")
        self._phase = "finished"

        return AnalysisFailure(
            code=ProviderFailureCode.SCIENTIFIC_NOT_STARTED,
            message=message,
            error=error,
            reporting=self.reporting,
            diagnostic_secrets=self.diagnostic_secrets,
        )

    def _scientific_failure(self, code, message, *, cause=None):
        self.offering.withdraw(cause if cause is not None else self._observation)
        error = self._failure_diagnostic("scientific_failure", cause=cause)
        self._phase = "finished"

        return AnalysisFailure(
            code=ProviderFailureCode(code),
            message=message,
            error=error,
            reporting=self.reporting,
            diagnostic_secrets=self.diagnostic_secrets,
        )

    def _failure(self, kind, message=None, **facts):
        published = self.offering.lane.failure_policy.resolve(
            ClassifiedPreparationFailure(
                kind.value,
                None if message is None else ProviderDiagnosticText(message),
            )
        )

        if published is None:
            raise FailureContractError("preparation_failure_requires_local_recovery")

        self._phase = "finished"

        reports = ()
        model_report = None

        if kind is FailureKind.INTERPRETER_UNAVAILABLE:
            redact = operator_redactor(secrets=self.diagnostic_secrets)
            reports = tuple((visit, redact(report)) for (visit, report) in self._interpretation.reported_input_problems)

            # Select the primary outcome of the last visit before any HTTP retry history.
            exhausted = facts["cause"].__cause__
            if (type(exhausted) is InterpretationFailed) and exhausted.failures:
                final_visit = exhausted.failures[-1][0]
                current = next(error for visit, error in exhausted.failures if visit == final_visit)

                if (type(current) is ModelReportedInterpretationProblem) and (type(current.__cause__) is ReportedInputProblem):
                    model_report = diagnostic_text(redact(current.__cause__.message), secrets=self.diagnostic_secrets, limit=384)

        stage = "input_interpretation" if kind is FailureKind.INTERPRETER_UNAVAILABLE else "preparation_failure"
        error = self._failure_diagnostic(stage, model_report=model_report, kind=kind.value, **facts)

        message = published.failure_message

        if reports:
            # Give the operator history its own origin. Even a Job allowing
            # operator fields can only read facts from its own diagnostic root.
            # Split only after redaction to preserve entire credentials for scrubbing.
            with sensitivity(Sensitivity.OPERATOR, independent=True):
                unverified_model_reports = tuple(
                    (visit, tuple(report[start : start + 2048] for start in range(0, len(report), 2048)))
                    for (visit, report) in reports
                )
                history = DiagnosticSnapshot.from_message(t"{unverified_model_reports=}")

            captured = capture_diagnostic(error, diagnostic_secrets=self.diagnostic_secrets)
            error = replace(captured, children=(*captured.children, history))

        return AnalysisFailure(
            code=ProviderFailureCode(published.failure_code),
            message=message,
            error=error,
            reporting=self.reporting,
            diagnostic_secrets=self.diagnostic_secrets,
        )

    def _failure_diagnostic(
        self,
        stage: str,
        *,
        cause=None,
        model_report: str | None = None,
        **facts
    ) -> DiagnosticError:
        """Capture current scientific facts; SDK diagnostics own causal projection."""

        sources = Sensitive(
            (self._acknowledged.admission.execution_attempt_ref, self._acknowledged.start.input.input_fingerprint),
            Sensitivity.OPERATOR,
        )

        facts.update(generation=self.scope.generation_id, candidate_sha256=self._candidate_digest)
        causes = [cause] if cause is not None else []

        if self._submissions:
            submission = self._submissions[-1]
            facts["reservation"] = tuple(asdict(submission.invocation.reservation).items())

            if submission.operation is not None:
                facts["operation"] = tuple(asdict(submission.operation.reference).items())

        observed = self._observation

        if isinstance(observed, NotAdmitted):
            facts["admission_refusal"] = observed.code.value
        elif observed is not None:
            facts["science"] = (
                ("outcome", observed.outcome.value if observed.outcome else None),
                ("result_state", observed.result_state.value),
            )

            causes.extend(failure.cause for failure in observed.failures)

        if self._native_observation_failure is not None:
            causes.append(self._native_observation_failure)

        if self._received_report is not None:
            facts["scientific_report_sha256"] = "sha256:" + sha256(self._received_report).hexdigest()

        details = Sensitive(tuple(facts.items()), Sensitivity.OPERATOR)
        stage = Sensitive(stage, Sensitivity.PUBLIC)

        with sensitivity(Sensitivity.OPERATOR):
            if model_report is None:
                error = DiagnosticError(t"NMRPeak analysis {stage=}; {sources=}; {details=}.")
            else:
                # A model can quote this Job, but its explanation remains unverified.
                model_report = Sensitive(Sensitive(model_report, Sensitivity.INPUT), Sensitivity.EXTERNAL)

                error = DiagnosticError(
                    t"Interpreter reported: {model_report}\n"
                    t"NMRPeak analysis {stage=}. {sources=}; {details=}."
                )

        if causes:
            error.__cause__ = causes[0] if len(causes) == 1 else BaseExceptionGroup("Scientific failure causes", causes)

        return error

    def _evidence(self, stage, **facts):
        if self._submissions:
            submission = self._submissions[-1]
            facts["reservation"] = asdict(submission.invocation.reservation)

            if submission.operation is not None:
                facts["operation"] = asdict(submission.operation.reference)

        if isinstance(self._observation, NotAdmitted):
            facts["admission_refusal"] = {
                "code": self._observation.code.value,
                "reason": diagnostic_text(self._observation.message, secrets=self.diagnostic_secrets),
            }
        elif self._observation is not None:
            observed = self._observation

            facts["science"] = {
                "outcome": observed.outcome.value if observed.outcome is not None else None,
                "result_state": observed.result_state.value,
                "failures": [
                    failure.cause
                    for failure in observed.failures
                ],
            }

        if self._native_observation_failure is not None:
            facts["native_observation"] = self._native_observation_failure

        if self._received_report is not None:
            facts["scientific_report_sha256"] = "sha256:" + sha256(self._received_report).hexdigest()

        root = {
            "stage": stage,
            "execution_attempt_ref": self._acknowledged.admission.execution_attempt_ref,
            "input_fingerprint": self._acknowledged.start.input.input_fingerprint,
            "generation": self.scope.generation_id,
            **facts,
        }

        return ProtectedEvidence(
            "nmrpeak.analysis_evidence.v1",
            failure_evidence_json(
                root,
                secrets=self.diagnostic_secrets,
                reporting=self.reporting,
                maximum_bytes=MAX_EVIDENCE_BYTES,
            ),
        )

    async def retire(self):
        self._closed = True

        if self._retirement is None:
            self._retirement = asyncio.create_task(contain_task_exit(self._retire_owners))

        await asyncio.shield(self._retirement)

    async def _retire_interpretation(self):
        failures = []

        for observe in (self._interpretation.retire, self._interpretation.join):
            try:
                await observe()
            except BaseException as cause:
                if all((cause is not earlier) for earlier in failures):
                    failures.append(cause)

        if len(failures) == 1:
            raise failures[0]

        if failures:
            raise BaseExceptionGroup("Interpreter retirement and task observation failed independently", failures)

    async def _retire_science(self):
        failures = []

        if self._analysis is not None:
            try:
                self._analysis.request_stop()
            except BaseException as cause:
                failures.append(cause)
                self.offering.withdraw(cause)
                self.offering.request_retirement()

        for consumer in self._consumers:
            try:
                await consumer.wait_for_acceptance()

                if not self.offering.retirement_requested:
                    control = consumer.release

                    if control is None:
                        control = consumer.operation.release_result(consumer.result)

                    await self._settle_scientific_cleanup(control)
            except BaseException as cause:
                failures.append(cause)
                self.offering.withdraw(cause)
                self.offering.request_retirement()

        if self.offering.withdrawal_cause is not None:
            self.offering.request_retirement()

        if self._analysis is not None:
            try:
                await self._settle_scientific_cleanup(self._analysis.close())
                await self._review_model_health()
            except BaseException as cause:
                failures.append(cause)
                self.offering.withdraw(cause)
                self.offering.request_retirement()

        if self.offering.retirement_requested:
            try:
                await self.offering.retire()
            except BaseException as cause:
                failures.append(cause)

            if self.offering.retirement_confirmed and all(isinstance(cause, Exception) for cause in failures):
                if failures:
                    failure = BaseExceptionGroup("Scientific cleanup failed before native retirement", failures)

                    try:
                        self._report_failure(failure)
                    except BaseException as diagnostic:
                        raise BaseExceptionGroup(
                            "Scientific cleanup and failure reporting failed",
                            (failure, diagnostic)
                        ) from None

                return

        if failures:
            raise BaseExceptionGroup("Scientific report and resource settlement failed", failures)

    async def _settle_scientific_cleanup(self, control):
        observed = await control.observe(after=None, wait_seconds=0)

        while (not observed.settled) and (not observed.failures):
            if observed.allowance_expired:
                self.offering.withdraw(
                    TimeoutError("Scientific resource cleanup remains overdue; the model allocation must retire")
                )

                self.offering.request_retirement()

            observed = await control.observe(after=observed.revision, wait_seconds=1)

        await settle_cleanup(control)

    async def _review_model_health(self):
        """Successful cleanup does not erase faults from interrupted observations."""

        if self.offering.withdrawal_cause is not None:
            return

        for submission in self._submissions:
            if submission.operation is not None:
                observed = await submission.operation.observe(after=None, wait_seconds=0)

                if not _permits_model_reuse(observed):
                    self.offering.withdraw(observed)
                    self.offering.request_retirement()

                    return

    async def _retire_owners(self):
        results = await asyncio.gather(
            contain_task_exit(self._retire_interpretation),
            contain_task_exit(self._retire_science),
            return_exceptions=True,
        )

        failures = [result for result in results if isinstance(result, BaseException)]

        if len(failures) == 1:
            raise failures[0]

        if failures:
            raise BaseExceptionGroup("Interpretation and science retirement failed independently", failures)


def _permits_model_reuse(observed):
    if not observed.finished:
        return False

    if observed.outcome is Outcome.SUCCEEDED:
        return (not observed.failures) and (observed.result_state is not ResultState.ENCODING_FAILED)

    if len(observed.failures) != 1:
        return False

    failure = observed.failures[0]

    if observed.outcome is Outcome.REJECTED:
        return (
            (failure.phase == "calculation") and
            isinstance(failure.cause, ScientificRejection) and
            (failure.cause.code == "token_limit_exceeded")
        )

    return (
        _scientific_method_did_not_start(observed) and
        (failure.phase == "start") and
        (
            isinstance(failure.cause, StartDeadlineExpired) or
            (observed.stop_requested and (type(failure.cause) is PermissionError))
        )
    )


def _scientific_method_did_not_start(observed):
    """SDK dispatch includes initialization before the scientific method enters."""

    if not observed.finished:
        return False

    if observed.dispatch is DispatchState.NOT_STARTED:
        return True

    return (
        (observed.outcome is None) and
        (len(observed.failures) == 1) and
        (observed.failures[0].phase in {"start", "instance_initialization", "analysis_initialization", "decoding"})
    )
