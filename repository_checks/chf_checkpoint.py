"""CHF scientific checkpoint namespace and release identity."""

from pathlib import Path

from repository_checks.checkpoint import CheckpointImportSpec
from repository_checks.chf_release import CHF_RELEASE_SPEC

VOLUME_SCHEMA_ID = "nmrpeak.checkpoint_volume.chf.v1"
VOLUME_PREFIX = "nmrpeak-chf-checkpoint-"

CHF_CHECKPOINT_SPEC = CheckpointImportSpec(
    lane_name="CHF",
    release_directory=Path("models/nmrpeak_chf_v1/releases"),
    volume_schema_id=VOLUME_SCHEMA_ID,
    volume_prefix=VOLUME_PREFIX,
    release=CHF_RELEASE_SPEC,
)
