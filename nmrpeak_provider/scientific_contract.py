"""Identify current scientific operations separately from archived UDS contracts."""

from .product_result import HF_RESULT_IDENTITY

HF_SCIENTIFIC_CONTRACT_ID = "nmrpeak.contribution.hf.v1"
CHF_SCIENTIFIC_CONTRACT_ID = "nmrpeak.contribution.chf.v1"
HF_ARCHIVED_RUNNER_CONTRACT_ID = "nmrpeak.runner_session.hf.v1"
CHF_ARCHIVED_RUNNER_CONTRACT_ID = "nmrpeak.runner_session.chf.v1"


def require_current_scientific_contract(facts):
    """Historical generation reads never authorize current scientific execution."""
    expected = (HF_SCIENTIFIC_CONTRACT_ID if facts.identity is HF_RESULT_IDENTITY
                else CHF_SCIENTIFIC_CONTRACT_ID)
    if facts.runner_contract_id != expected:
        raise ValueError(
            "Cannot start SDK science under a historical runner contract; explicitly select a new scientific generation"
        )
