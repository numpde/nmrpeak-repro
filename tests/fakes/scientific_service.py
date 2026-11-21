"""Provide checkpoint-free SDK allocations to service adapter/controller tests."""

from contextlib import asynccontextmanager
from dataclasses import replace

from nmrpeak_provider.generation_runtime import GenerationLane
from nmrpeak_provider.lifecycle_lane import HF_LIFECYCLE_LANE, CHF_LIFECYCLE_LANE
from nmrpeak_provider.scientific_execution import prepare_scientific_offering
from tests.fakes.scientific_contribution import CheckpointFreeHf, CheckpointFreeChf
from tests.unit.test_generation_runtime import generation
from tests.unit.test_scientific_execution import process_owner, DEADLINES


@asynccontextmanager
async def scientific_lane(name, *, rejected_validations=0, validate_seconds=5, generate_seconds=5,
                          close_seconds=1, markers=(), start=True):
    with process_owner(name) as (endpoint, scratch, witness, selected, model_input):
        lane = HF_LIFECYCLE_LANE if name == "hf" else CHF_LIFECYCLE_LANE
        configured = GenerationLane(lane, generation(lane.offering.analysis_kind_ref, name + "-scientific"), selected.result_facts)
        for marker in markers:
            (witness / marker).touch()
        if rejected_validations:
            (witness / "reject_remaining").write_text(str(rejected_validations))
        offering = await prepare_scientific_offering(
            str(endpoint), configured, replace(DEADLINES, close_seconds=close_seconds,
                                              validate_seconds=validate_seconds, generate_seconds=generate_seconds),
        )
        offering.witness = witness
        offering.contribution_type = CheckpointFreeHf if name == "hf" else CheckpointFreeChf
        offering.constructor = "tests.fakes.scientific_contribution:construct_" + name
        try:
            if start:
                await offering.start()
            yield configured, offering, witness, model_input
        finally:
            await offering.retire()
