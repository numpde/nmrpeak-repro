"""Render product-owned input issues with relevant redacted evidence."""

from __future__ import annotations

import re

from .diagnostic_text import diagnostic_text
from .failure_message import is_failure_message
from .product_input import InputIssue, InputRejectionReason

from .input_rejection import (
    MAXIMUM_TOKENIZED_INPUT_LENGTH,
    NmrpeakInputRejectionReason,
    input_rejection_diagnostic,
)


_SAFE_EXPECTED = re.compile(r"[A-Za-z0-9 ,;:_/\-]+", re.ASCII)


def _constraint(issue: InputIssue) -> str:
    detail = _constraint_description(issue)

    return detail + ("; observed " + diagnostic_text(issue.observed, limit=320) if issue.observed else "")


def _constraint_description(issue: InputIssue) -> str:
    reason = issue.reason

    if reason is InputRejectionReason.INVALID_UTF8:
        return "the input is not valid UTF-8 text"

    if reason is InputRejectionReason.EMPTY_INPUT:
        return "the submitted description is empty"

    if reason is InputRejectionReason.DISALLOWED_CONTROL:
        return "the submitted description contains a prohibited control character"

    if reason is InputRejectionReason.INVALID_JSON:
        if (issue.line is not None) and (issue.column is not None):
            return f"JSON syntax is invalid at line {issue.line}, column {issue.column}"

        return "the input is not valid JSON"

    if reason is InputRejectionReason.DUPLICATE_FIELD:
        return "the JSON document contains a duplicate field"

    if reason is InputRejectionReason.DOCUMENT_TOO_LARGE:
        maximum_bytes = issue.maximum_bytes

        return (
            f'the input exceeds its document byte limit ({maximum_bytes=})'
            if maximum_bytes is not None
            else 'the input exceeds its document byte limit'
        )

    if reason is InputRejectionReason.INVALID_FORMULA:
        return "the molecular formula has invalid syntax"

    if reason is InputRejectionReason.UNSUPPORTED_MULTIPLICITY:
        return "the proton multiplicity label is unsupported by this model"

    if reason is InputRejectionReason.COUPLING_MUST_BE_NONNEGATIVE:
        return "the coupling must be nonnegative"

    if reason is InputRejectionReason.WRONG_SPECTRA:
        if issue.expected == "1H and 13C spectra":
            return "this model requires exactly a 1H spectrum and a 13C spectrum"

        if issue.expected == "1H spectrum":
            return "this model requires exactly a 1H spectrum"

        return "the required spectra for this model are missing or differ"

    if reason is InputRejectionReason.INVALID_STRUCTURE:
        expected = issue.expected

        if (expected is not None) and (len(expected) <= 160) and (_SAFE_EXPECTED.fullmatch(expected) is not None):
            received = (
                f"; received {issue.received_type}"
                if issue.received_type
                in {
                    "JSON null",
                    "JSON boolean",
                    "JSON number",
                    "JSON string",
                    "JSON array",
                    "JSON object",
                    "a non-JSON value",
                }
                else ""
            )

            return f"expected {expected}{received}"

        return "the required NMRPeak input shape was not met"

    raise AssertionError("unhandled NMRPeak input issue")


def _location(issue: InputIssue) -> str:
    return f" at {issue.pointer}" if issue.pointer else ""


def render_source_issue(issue: InputIssue, *, structured: bool) -> str:
    """Publish a source-attributed diagnostic only for the direct Job bytes."""

    detail = _constraint(issue)

    format_help = (
        " If you meant prose beginning with '{' or '[', prefix it with ordinary words."
        if (structured) and
        (issue.path == ()) and
        (
            issue.reason
            in {
                InputRejectionReason.INVALID_JSON,
                InputRejectionReason.INVALID_STRUCTURE,
            }
        ) and
        (
            issue.expected
            not in {
                "UTF-8 text without a byte-order mark",
                "printable UTF-8 text after JSON whitespace",
            }
        )
        else ""
    )

    message = (
        f"Input rejected{_location(issue)}: {detail}. "
        f"Generation did not start. Correct the submitted Job and try again." + format_help
    )

    if not is_failure_message(message):
        raise ValueError("rendered source issue violates the Attempt message contract")

    return message


def render_candidate_correction(issue: InputIssue) -> str:
    """Give the assistant its rejected field, constraint and redacted excerpt."""

    message = (
        f"The interpreted candidate{_location(issue)} was rejected: "
        f"{_constraint(issue)}. Correct the candidate using only facts in the "
        f"submitted source; do not invent, omit, or substitute measurements."
    )

    if not is_failure_message(message):
        raise ValueError("rendered candidate issue violates the correction contract")

    return message


def render_direct_runner_rejection(token_count: int) -> str:
    """Publish a measured direct-input constraint without runner-authored prose."""

    input_rejection_diagnostic(NmrpeakInputRejectionReason.TOKEN_LIMIT_EXCEEDED, token_count)

    message = (
        f"Input rejected: this complete input produced {token_count} tokenizer tokens; "
        f"this model accepts at most {MAXIMUM_TOKENIZED_INPUT_LENGTH}. "
        f"Generation did not start. Preserve all measurements when revising the "
        f"Job; contact the provider if the complete input cannot fit."
    )

    if not is_failure_message(message):
        raise ValueError("rendered runner rejection violates the Attempt contract")

    return message


def render_direct_scientific_rejection() -> str:
    """Publish the confirmed token constraint without inventing an absent count."""

    return (
        "Input rejected: this complete input exceeds this model's tokenizer limit. "
        "Generation did not start. Preserve all measurements when revising the "
        "Job; contact the provider if the complete input cannot fit."
    )


def render_candidate_token_rejection() -> str:
    """Permit source-faithful interpretation repair after confirmed token refusal."""

    return (
        "The complete interpreted input exceeds this model's tokenizer limit. "
        "Preserve all supplied measurements: do not invent, omit, or substitute "
        "scientific data to fit. Correct only an interpretation error justified "
        "by the submitted source."
    )
