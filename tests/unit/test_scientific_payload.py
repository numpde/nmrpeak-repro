"""Measure provider-domain bounds through the installed scientific SDK codecs."""

from dataclasses import replace
from decimal import MAX_EMAX, getcontext
import json
import unittest

from provider_core.attempt_record import MAX_EVIDENCE_BYTES, ProtectedEvidence
from provider_core.diagnostics import failure_evidence
from provider_core.hosting import settle_cleanup
from provider_core.process_wire import (
    MAX_DIAGNOSTIC_CHARACTERS, MAX_FAILURE_NODES, MAX_FRAME_BYTES,
    MAX_TRACEBACK_FRAMES, MAX_TRACEBACK_LOCATION_CHARACTERS, decode_frame, frame,
)
from provider_core.submission import Submission

from nmrpeak_provider.canonical_json import canonical_json_bytes
from nmrpeak_provider.interpretation_capability import _InterpretationCapability
from nmrpeak_provider.nmrpeak_science import GeneratedCandidates, NmrpeakContribution
from nmrpeak_provider.product_input import MAX_JOB_INPUT_BYTES, InputRejected, parse_job_input
from nmrpeak_provider.product_result import MAX_CANDIDATES, MAX_GENERATED_BYTES
from tests.fakes.interpreter_values import HF_VALUE, VALUE
from tests.fakes.scientific_service import scientific_lane


def full_request(name, shape):
    """Fill a legal public document, not a claim that every case passes tokenization."""
    document = json.loads(json.dumps(HF_VALUE if name == "hf" else VALUE))
    model = document["model_input"]
    model["formula"] = "C"
    spectra = model["spectra"]
    peak = {"shift_lo": "1", "shift_hi": "1e-27", "integral": "1", "multiplicity": "s", "j_hz": []}
    spectra["1H"]["peaks"] = [peak]
    if name == "chf":
        spectra["13C"]["peaks"] = [{"shift": "1e-1000000000" if shape == "exponents" else "0"}]
    if shape == "protons":
        cost = len(canonical_json_bytes(peak)) + 1
        spectra["1H"]["peaks"] *= 1 + (MAX_JOB_INPUT_BYTES - len(canonical_json_bytes(document))) // cost
    elif shape in ("couplings", "exponents"):
        value = "0" if shape == "couplings" else "1e-1000000000"
        count = (MAX_JOB_INPUT_BYTES - len(canonical_json_bytes(document))) // (len(value) + 3)
        peak["j_hz"] = [value] * count
    elif shape == "carbons":
        spectra["13C"]["peaks"] *= 1 + (MAX_JOB_INPUT_BYTES - len(canonical_json_bytes(document))) // 14
    model["formula"] += "1" * (MAX_JOB_INPUT_BYTES - len(canonical_json_bytes(document)))
    return document


def maximal_remote_failure():
    """Synthetic SDK-legal diagnostic metadata, not an observed model traceback."""
    name = "\U00010400" * MAX_TRACEBACK_LOCATION_CHARACTERS
    namespace = {}
    source = f"def {name}(depth, message):\n    if depth:\n        return {name}(depth - 1, message)\n    raise RuntimeError(message)\n"
    exec(compile(source, name, "exec"), namespace)
    errors = []
    for _ in range(MAX_FAILURE_NODES):
        try:
            namespace[name](MAX_TRACEBACK_FRAMES, "\U00010400" * MAX_DIAGNOSTIC_CHARACTERS)
        except RuntimeError as error:
            errors.append(error)
    return ExceptionGroup("Conservative scientific diagnostic envelope", errors)


class ScientificPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_input_bounds_fit_actual_sdk_payload_and_submit_frame(self):
        # Disjoint minimum source costs: 13C + 75P + 3J <= S. Allow 32 extra
        # bytes per compact decimal, 64 per centroid and 128 per proton structure.
        # Couplings have the worst growth/source ratio, 32/3, so this bound also
        # covers every mixture of peaks, couplings and formula within S bytes.
        source_limit = MAX_JOB_INPUT_BYTES
        upper_bound = source_limit + (32 * source_limit + 2) // 3 + 2048
        self.assertEqual(getcontext().prec, 28)
        self.assertLessEqual(len(str(MAX_EMAX + source_limit)), 20)
        for name in ("hf", "chf"):
            async with scientific_lane(name) as (configured, offering, _, _):
                analysis = offering.open_analysis()
                call = offering.call(offering.contribution_type.prepare)
                policy = offering.operation_policy("preparing")
                try:
                    for shape in ("formula", "protons", "couplings", "exponents", *(("carbons",) if name == "chf" else ())):
                        with self.subTest(family=name, shape=shape):
                            document = full_request(name, shape)
                            raw = canonical_json_bytes(document)
                            self.assertEqual(len(raw), source_limit)
                            admitted = parse_job_input(raw, configured.lane.offering)
                            interpreted = _InterpretationCapability(configured.lane).construct_interpretation(document)
                            scientific_input = configured.lane.bind_runner_input(admitted)
                            self.assertEqual(scientific_input, configured.lane.bind_runner_input(interpreted))
                            with self.assertRaises(InputRejected):
                                parse_job_input(raw + b" ", configured.lane.offering)
                            submission = Submission.from_call(
                                analysis_executor=analysis, call_binding=call, scientific_input=scientific_input,
                                states={}, reservation_ref=analysis.reservation(allocation=offering.hosted.allocation),
                                operation_policy=policy,
                            )
                            payload = submission.invocation.payload
                            request = frame({"action": "submit", "invocation": submission.invocation})
                            bound_frame = frame({"action": "submit", "invocation": replace(submission.invocation, payload=b" " * upper_bound)})
                            self.assertLessEqual(len(payload), upper_bound)
                            self.assertLess(upper_bound, policy.reject_encoded_input_over_bytes)
                            self.assertLessEqual(len(bound_frame) - 4, MAX_FRAME_BYTES)
                            print(json.dumps({"family": name, "input_shape": shape, "source_bytes": len(raw),
                                              "payload_bytes": len(payload), "frame_bytes": len(request),
                                              "conservative_payload_bound": upper_bound,
                                              "bound_frame_bytes": len(bound_frame)}), flush=True)
                finally:
                    await settle_cleanup(analysis.close())

    async def test_scientific_result_upper_bound_includes_json_escape_expansion(self):
        for name in ("hf", "chf"):
            async with scientific_lane(name) as (_, offering, _, _):
                call = offering.call(NmrpeakContribution.generate)
                payload = call.encode_result(GeneratedCandidates(("\\" * MAX_GENERATED_BYTES,) * MAX_CANDIDATES))
                reply = frame({"ok": True, "value": payload})
                self.assertLess(len(payload), offering.operation_policy("running").reject_encoded_result_over_bytes)
                self.assertLessEqual(len(reply) - 4, MAX_FRAME_BYTES)
                print(json.dumps({"family": name, "result_upper_bound_bytes": len(payload),
                                  "result_frame_bytes": len(reply)}), flush=True)

    def test_remote_failure_envelope_fits_protected_evidence(self):
        encoded = frame({"ok": True, "value": maximal_remote_failure()})
        decoded = decode_frame(encoded[4:])["value"]
        content = canonical_json_bytes({"science": {"outcome": "succeeded", "failures": [failure_evidence(decoded, secrets=())]}})
        print(json.dumps({"failure_frame_bytes": len(encoded), "protected_failure_bytes": len(content),
                          "protected_evidence_limit": MAX_EVIDENCE_BYTES}), flush=True)
        ProtectedEvidence("nmrpeak.analysis_evidence.v1", content)
