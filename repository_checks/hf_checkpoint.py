"""HF scientific checkpoint namespace and release identity."""

from pathlib import Path

from repository_checks.checkpoint import CheckpointImportSpec
from repository_checks.hf_release import HF_RELEASE_SPEC

VOLUME_SCHEMA_ID = "nmrpeak.checkpoint_volume.hf.v1"
VOLUME_PREFIX = "nmrpeak-hf-checkpoint-"

HF_CHECKPOINT_SPEC = CheckpointImportSpec(
    lane_name="HF",
    release_directory=Path("models/nmrpeak_hf_v1/releases"),
    volume_schema_id=VOLUME_SCHEMA_ID,
    volume_prefix=VOLUME_PREFIX,
    release=HF_RELEASE_SPEC,
)
