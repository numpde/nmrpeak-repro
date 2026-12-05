"""Keep both scientific lanes' checkpoint ownership and marker contracts exact."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
import zipfile

from repository_checks.checkpoint import (
    OWNER_LABEL,
    CheckpointOperationRejected,
    CheckpointVolume,
    admit_volume,
    checkpoint_volume_name,
    prepare_checkpoint_member,
    require_volume_name,
    volume_labels,
    volume_marker,
)

from repository_checks.checkpoint_release import CheckpointRelease
from repository_checks.chf_checkpoint import CHF_CHECKPOINT_SPEC
from repository_checks.hf_checkpoint import HF_CHECKPOINT_SPEC


class CheckpointIdentityTests(unittest.TestCase):
    def test_each_lane_binds_namespace_labels_and_marker_to_the_actual_bytes(self) -> None:
        for checkpoint_spec in (HF_CHECKPOINT_SPEC, CHF_CHECKPOINT_SPEC):
            with self.subTest(lane=checkpoint_spec.lane_name):
                checkpoint_sha256 = 'sha256:' + 'a' * 64

                checkpoint_volume = CheckpointVolume(
                    name=checkpoint_volume_name(checkpoint_spec, checkpoint_sha256),
                    checkpoint_sha256=checkpoint_sha256,
                    operation_nonce='b' * 32,
                )

                labels = volume_labels(checkpoint_spec, checkpoint_volume)
                observed = {'Name': checkpoint_volume.name, 'Driver': 'local', 'Labels': labels}

                self.assertEqual(
                    checkpoint_volume,
                    admit_volume(
                        checkpoint_spec=checkpoint_spec,
                        observed_volume=observed,
                        requested_name=checkpoint_volume.name
                    ),
                )

                release = CheckpointRelease(
                    release_name='fixture',
                    checkpoint_bytes=7,
                    checkpoint_sha256=checkpoint_sha256
                )

                marker = json.loads(volume_marker(checkpoint_spec, checkpoint_volume, release))

                self.assertEqual(checkpoint_spec.release.archive_member, marker['archive_member'])
                self.assertEqual(checkpoint_spec.release.runner_ref, marker['runner_ref'])
                self.assertEqual(checkpoint_spec.volume_schema_id, marker['schema_id'])
                self.assertEqual(checkpoint_volume.operation_nonce, marker['operation_nonce'])

    def test_foreign_labels_nonce_and_cross_lane_names_are_rejected(self) -> None:
        checkpoint_sha256 = 'sha256:' + 'a' * 64

        checkpoint_volume = CheckpointVolume(
            name=checkpoint_volume_name(HF_CHECKPOINT_SPEC, checkpoint_sha256),
            checkpoint_sha256=checkpoint_sha256,
            operation_nonce='b' * 32,
        )

        observed = {
            'Name': checkpoint_volume.name,
            'Driver': 'local',
            'Labels': volume_labels(HF_CHECKPOINT_SPEC, checkpoint_volume),
        }

        for (label_name, label_value) in (
            (OWNER_LABEL, 'foreign'),
            ('io.github.numpde.nmrpeak.operation', 'not-a-nonce'),
            ('extra', 'field'),
        ):
            with self.subTest(label=label_name):
                changed_identity = deepcopy(observed)
                changed_identity['Labels'][label_name] = label_value

                with self.assertRaises(CheckpointOperationRejected):
                    admit_volume(
                        checkpoint_spec=HF_CHECKPOINT_SPEC,
                        observed_volume=changed_identity,
                        requested_name=checkpoint_volume.name,
                    )

        with self.assertRaises(CheckpointOperationRejected):
            require_volume_name(CHF_CHECKPOINT_SPEC, checkpoint_volume.name)

    def test_retained_member_preserves_the_selected_lane_bytes_and_rejects_drift(self) -> None:
        for checkpoint_spec in (HF_CHECKPOINT_SPEC, CHF_CHECKPOINT_SPEC):
            with self.subTest(lane=checkpoint_spec.lane_name), TemporaryDirectory() as checkpoint_directory:
                checkpoint_root = Path(checkpoint_directory)
                checkpoint_bytes = b'scientific fixture bytes'
                archive = checkpoint_root / 'weights.zip'
                member = zipfile.ZipInfo(checkpoint_spec.release.archive_member)
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | 0o644) << 16

                with zipfile.ZipFile(archive, 'w') as bundle:
                    bundle.writestr(member, checkpoint_bytes)

                release = CheckpointRelease(
                    release_name='fixture',
                    checkpoint_bytes=len(checkpoint_bytes),
                    checkpoint_sha256='sha256:' + sha256(checkpoint_bytes).hexdigest(),
                )

                retained_member = checkpoint_root / 'checkpoint.pt'

                prepare_checkpoint_member(
                    checkpoint_spec=checkpoint_spec,
                    archive=archive,
                    release=release,
                    retained_member=retained_member
                )

                self.assertEqual(checkpoint_bytes, retained_member.read_bytes())

                wrong_release = CheckpointRelease(
                    release_name='fixture',
                    checkpoint_bytes=len(checkpoint_bytes),
                    checkpoint_sha256='sha256:' + '0' * 64,
                )

                with self.assertRaises(CheckpointOperationRejected):
                    prepare_checkpoint_member(
                        checkpoint_spec=checkpoint_spec,
                        archive=archive,
                        release=wrong_release,
                        retained_member=checkpoint_root / 'rejected.pt',
                    )

                self.assertTrue((checkpoint_root / 'rejected.pt').is_file())
