"""Prove the complete CHF scientific projection at its owning seam."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

from nmrpeak_provider.chf_binding import (
    bind_chf_runner_input,
    materialize_chf_nmrpeak_document,
    parse_chf_runner_input,
)
from nmrpeak_provider.hf_binding import bind_hf_runner_input, parse_hf_runner_input, materialize_hf_nmrpeak_document
from nmrpeak_provider.product import HF_OFFERING, NMRPEAK_PRODUCT
from tests.fakes.interpreter_values import VALUE
from nmrpeak_provider.product_input import ChfModelInput, parse_job_input


CHF = NMRPEAK_PRODUCT.offerings[1]


class ChfBindingTests(unittest.TestCase):
    def test_admitted_input_has_one_exact_runner_projection(self) -> None:
        raw = json.dumps(
            {
                "schema_id": "nmrpeak.structure_generation.request.v1",
                "model_input": {
                    "formula": "O3H16C17N2",
                    "spectra": {
                        "1H": {
                            "peaks": [
                                {
                                    "shift_lo": "3.71",
                                    "shift_hi": "3.68",
                                    "integral": "3",
                                    "multiplicity": "t",
                                    "j_hz": ["1.0", "7.1"],
                                },
                                {
                                    "shift_lo": "4.91",
                                    "shift_hi": "4.99",
                                    "integral": "2",
                                    "multiplicity": "m",
                                    "j_hz": [],
                                },
                            ]
                        },
                        "13C": {
                            "peaks": [
                                {"shift": "70.0"},
                                {"shift": "109.4"},
                                {"shift": "109.4"},
                            ]
                        },
                    },
                },
            },
            separators=(",", ":"),
        ).encode("utf-8")

        admitted = parse_job_input(raw, CHF)
        if not isinstance(admitted, ChfModelInput):
            self.fail("The CHF offering did not produce a CHF model input")

        runner_input = bind_chf_runner_input(admitted)

        self.assertEqual(
            b'{"c_nmr_peaks":[{"delta (ppm)":"109.4"},{"delta (ppm)":"109.4"},{"delta (ppm)":"70"}],"h_nmr_peaks":[{"category":"m","centroid":"4.95","j_values":"_","nH":2},{"category":"t","centroid":"3.695","j_values":"7.1_1_","nH":3}],"molecular_formula":"O3H16C17N2"}',
            runner_input.canonical_bytes(),
        )
        self.assertEqual(
            {
                "c_nmr_peaks": [
                    {"delta (ppm)": 109.4},
                    {"delta (ppm)": 109.4},
                    {"delta (ppm)": 70.0},
                ],
                "h_nmr_peaks": [
                    {
                        "category": "m",
                        "centroid": 4.95,
                        "j_values": "_",
                        "nH": 2,
                    },
                    {
                        "category": "t",
                        "centroid": 3.695,
                        "j_values": "7.1_1_",
                        "nH": 3,
                    },
                ],
                "molecular_formula": "O3H16C17N2",
            },
            materialize_chf_nmrpeak_document(runner_input),
        )

    def test_negative_fractional_shifts_survive_both_family_round_trips(self) -> None:
        document = json.loads(json.dumps(VALUE))
        protons = document["model_input"]["spectra"]["1H"]["peaks"]
        protons[0]["shift_lo"] = protons[0]["shift_hi"] = "-0.1"
        protons.append({"shift_lo": "2.5", "shift_hi": "2.5", "integral": "1",
                        "multiplicity": "s", "j_hz": []})
        document["model_input"]["spectra"]["13C"]["peaks"] = [{"shift": "-0.2"}, {"shift": "40"}]
        projected = bind_chf_runner_input(parse_job_input(json.dumps(document).encode(), CHF))
        restored = parse_chf_runner_input(json.loads(projected.canonical_bytes()))
        expected = {
            "molecular_formula": "C2H6O",
            "h_nmr_peaks": [
                {"category": "s", "centroid": 2.5, "j_values": "_", "nH": 1},
                {"category": "t", "centroid": -0.1, "j_values": "7.1_", "nH": 3},
            ],
            "c_nmr_peaks": [{"delta (ppm)": 40.0}, {"delta (ppm)": -0.2}],
        }
        self.assertEqual(materialize_chf_nmrpeak_document(restored), expected)

        del document["model_input"]["spectra"]["13C"]
        projected = bind_hf_runner_input(parse_job_input(json.dumps(document).encode(), HF_OFFERING))
        restored = parse_hf_runner_input(json.loads(projected.canonical_bytes()))
        del expected["c_nmr_peaks"]
        self.assertEqual(materialize_hf_nmrpeak_document(restored), expected)

    def test_private_shift_parser_still_rejects_noncanonical_zero(self) -> None:
        document = bind_chf_runner_input(parse_job_input(json.dumps(VALUE).encode(), CHF)).wire_document()
        for shift in ("-0", "-0.0", "0.0", "-00.1"):
            with self.subTest(shift=shift):
                document["c_nmr_peaks"][0]["delta (ppm)"] = shift
                with self.assertRaisesRegex(ValueError, "canonical decimal"):
                    parse_chf_runner_input(document)

    def test_exponent_zeros_render_within_a_bounded_address_space(self) -> None:
        script = """import resource
from decimal import Decimal
from nmrpeak_provider.nmrpeak_binding import canonical_decimal_text
limit = 128 * 1024 * 1024
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
for value in ("0e-1000000000", "-0e-1000000000", "0e+1000000000", "-0e+1000000000"):
    print(canonical_decimal_text(Decimal(value)))
"""
        completed = subprocess.run(
            [sys.executable, "-P", "-B", "-c", script],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.splitlines(), ["0", "0", "0", "0"])


if __name__ == "__main__":
    unittest.main()
