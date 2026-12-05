"""Keep Zenodo identity and the consumer's actual shared byte-owner wiring."""

from hashlib import md5
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from repository_checks.nmrpeak_weights import (
    ARCHIVE_PATH,
    DECLARATION_PATH,
    WeightsAcquisitionRejected,
    check_weights,
    fetch_weights,
)


class NmrpeakWeightsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.weights_directory = self.enterContext(TemporaryDirectory())
        self.repository_root = Path(self.weights_directory)
        self.weights_bytes = b'declared public weights bytes'

        self.declaration = {
            'schema_id': 'nmrpeak-weights-acquisition-v1',
            'doi': '10.5281/zenodo.19122815',
            'url': 'https://zenodo.org/records/19122815/files/weights.zip?download=1',
            'file_name': 'weights.zip',
            'byte_length': len(self.weights_bytes),
            'md5': md5(self.weights_bytes, usedforsecurity=False).hexdigest(),
        }

        declaration_path = self.repository_root / DECLARATION_PATH

        declaration_path.parent.mkdir(parents=True)
        declaration_path.write_text(json.dumps(self.declaration))

    def test_publisher_facts_reach_the_actual_shared_resumable_owner(self) -> None:
        artifact_pool = self.repository_root / 'pool'

        with patch(
            'make.bootstrap.acquisition.acquisition_tool.adapters.public_release.fetch_sized_artifact',
            autospec=True
        ) as transfer:
            fetch_weights(self.repository_root, artifact_pool)

        transfer.assert_called_once_with(
            artifact_pool,
            url=self.declaration['url'],
            name='weights.zip',
            size=len(self.weights_bytes),
            digest=self.declaration['md5'],
            algorithm='md5',
        )

    def test_check_rejects_symlink_and_wrong_checksum(self) -> None:
        weights_archive = self.repository_root / ARCHIVE_PATH

        weights_archive.parent.mkdir()
        original_archive = self.repository_root / 'source.zip'

        original_archive.write_bytes(self.weights_bytes)
        weights_archive.symlink_to(original_archive)

        with self.assertRaises(WeightsAcquisitionRejected) as linked_archive:
            check_weights(self.repository_root)

        self.assertIsNotNone(linked_archive.exception.__cause__)
        weights_archive.unlink()
        weights_archive.write_bytes(b'x' * len(self.weights_bytes))

        with self.assertRaisesRegex(WeightsAcquisitionRejected, 'MD5 differs'):
            check_weights(self.repository_root)

    def test_declaration_url_must_match_its_versioned_doi(self) -> None:
        self.declaration['url'] = 'https://zenodo.org/records/19098285/files/weights.zip?download=1'

        (self.repository_root / DECLARATION_PATH).write_text(json.dumps(self.declaration))

        with self.assertRaisesRegex(WeightsAcquisitionRejected, 'does not name'):
            check_weights(self.repository_root)
