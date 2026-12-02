"""Bound provider-owned interpretation inputs and the overall model budget."""

from __future__ import annotations

from dataclasses import dataclass
import math


MAX_INTERPRETER_ENDPOINTS = 4


@dataclass(frozen=True, slots=True, kw_only=True)
class InterpreterPolicy:
    interpretation_timeout_seconds: float

    def __post_init__(self) -> None:
        value = self.interpretation_timeout_seconds
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("interpretation_timeout_seconds must be positive and finite")
        object.__setattr__(self, "interpretation_timeout_seconds", float(value))


def conversation_policy(timeout_seconds):
    """Select Peak's existing conversation allowances for the shared owner."""
    return {
        "interpretation_budget_seconds": timeout_seconds,
        "reject_combined_messages_and_tools_over_bytes": 1024 * 1024,
        "end_model_visit_after_turns": 12,
        "end_model_visit_after_rejections": 3,
        "total_http_attempts_per_turn": 2,
        "connection_timeout_seconds": 10,
        "retain_history_up_to_bytes": 1024 * 1024,
        "retain_history_up_to_records": 48,
    }
